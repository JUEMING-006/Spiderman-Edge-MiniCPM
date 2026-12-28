import json
import http.client
import threading
import sqlite3
import time
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from board.edge.permissions import Access, Policy
from board.edge import security_lan as lan
from board.edge.service import Link, Commands
from spiderman.notifications.feishu_output import Receipt
from tests.test_edge_security_console import message, click
from tools.o5_coexist import BackgroundReader, QueryInbox, SessionGate, PassiveStore, PassiveHandler


class CoexistTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.home.chmod(0o700)
        cfg = dict(source_id='source', open_id='ou_test', chat_id='oc_test',
                   tenant_key='test', app_id='cli_example', max_event_age_ms=30000)
        path = self.home/'settings.json'
        path.write_text(json.dumps(cfg))
        path.chmod(0o600)
        self.access = Access(self.home, cfg)
        self.access.save(Policy())
        self.link = Link(cfg['chat_id'])
        self.link.output = Mock(disconnects=0, reconnected_at=0)
        self.link.output.is_connected.return_value = True
        self.link.output.send_card.return_value = Receipt('accepted', message_id='om_device')
        self.now = 1798459900000
        self.reader = BackgroundReader(self.home, lambda: (160, True), nullcontext,
                                       self.link, lambda: True, lambda: self.now)
        commands = Commands(cfg, ':memory:', 800)
        self.addCleanup(commands.db.close)
        self.inbox = QueryInbox(self.link, commands, self.reader, time.monotonic()+120)

    def poll(self, payload):
        self.link.receive(payload)
        self.inbox.poll(1200)

    def test_real_status_and_refresh(self):
        self.poll(message('状态'))
        self.link.deliver_one(*self.link.outbox.get_nowait())
        self.assertIn('飞书已连接', self.link.sent_menu.menu.summary)
        self.assertIn('相机关闭', self.link.sent_menu.menu.summary)
        self.assertEqual(('状态','异常','设备安全'), self.link.sent_menu.menu.actions)
        card = self.link.output.send_card.call_args.args[1]
        value = card['elements'][1]['actions'][0]['value']
        self.poll(click(value))
        self.assertTrue(self.link.outbox.get_nowait()[2].patch)
        self.poll(click(value))
        self.assertTrue(self.link.outbox.empty())

    def test_only_matching_query_and_no_audio_or_actions(self):
        wrong = message('状态', 900)
        wrong['event']['sender']['sender_id']['open_id'] = 'other'
        self.poll(wrong)
        for i, text in enumerate(('拍照', '设防', '语音喊话', '清空留证', '智能巡检')):
            self.poll(message(text, 910+i))
        self.assertTrue(self.link.outbox.empty())
        self.link.receive(message('状态'))
        self.link.output.disconnects += 1
        self.inbox.poll(1200)
        self.assertTrue(self.link.outbox.empty())

    def test_offline_and_privacy(self):
        self.link.output.is_connected.return_value = False
        self.assertNotIn('飞书已连接', self.reader.query('/device'))
        self.access.save(Policy(privacy=True))
        with self.assertRaises(PermissionError):
            self.reader.query('/device')

    def test_reports_are_read_from_live_wal_and_heartbeat_expires(self):
        folder = self.home/'security-lan'
        folder.mkdir()
        with closing(sqlite3.connect(folder/'control.sqlite')) as db:
            db.execute('pragma journal_mode=WAL')
            db.execute('create table devices(last_checked_at_ms,last_report_json,last_seen_at_ms)')
            db.execute('insert into devices values(null,null,?)', (self.now,))
            db.commit()
            self.assertIn('心跳1台', self.reader.query('/computer'))
            self.now += 16000
            self.assertIn('未见新心跳', self.reader.query('/computer'))
            db.execute('update devices set last_seen_at_ms=?', (self.now+2000,))
            db.commit()
            self.assertNotIn('心跳1台', self.reader.query('/computer'))

    def test_lan_routes_do_not_offer_pairing_or_work(self):
        self.assertEqual(set(PassiveHandler.routes), {'/api/v1/agent/heartbeat','/api/v1/agent/report'})
        store = Mock()
        self.assertEqual([], PassiveStore(store).pending_commands('pc'))
        store.pending_commands.assert_not_called()

    def test_passive_heartbeat_does_not_consume_a_pending_check(self):
        store = lan.LanStore(self.home/'test.sqlite')
        pc = store.enroll(store.create_pairing()['code'], label='test', agent_version='1',
                          capabilities=['security.check'], remote_ip='127.0.0.1')
        store.create_command(pc['device_id'], 'security.check')
        service = Mock(store=PassiveStore(store), tls=None, secure=True, allowed_networks=(),
                       max_request_bytes=131072, now_ms=lambda: self.now)
        server = lan._BoardServer(('127.0.0.1',0),service)
        server.RequestHandlerClass = PassiveHandler
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever,args=(.02,),daemon=True)
        worker.start()
        self.addCleanup(server.shutdown)

        def post(path, token=pc['device_token'], empty=False):
            with closing(http.client.HTTPConnection(*server.server_address, timeout=2)) as conn:
                conn.request('POST',path,b'' if empty else json.dumps(dict(version=lan.LAN_VERSION,
                             agent_version='1',status='ready')),
                             {'Authorization':'Bearer '+token, 'Content-Type':'application/json'})
                result = conn.getresponse()
                return result.status, result.read()
        path = '/api/v1/agent/heartbeat'
        self.assertEqual(401,post(path,'unregistered',empty=True)[0])
        status, body = post(path)
        self.assertEqual(200,status)
        self.assertEqual([],json.loads(body)['commands'])
        self.assertEqual(403,post('/api/v2/devices/join',empty=True)[0])
        service.permitted.return_value = False
        self.assertEqual(403,post(path,empty=True)[0])
        self.assertEqual(1,len(store.pending_commands(pc['device_id'])))

    def test_stop_on_memory_timeout_revocation_or_session_end(self):
        gate = SessionGate(100)
        gate.check(10, 160)
        for now, mem in [(10,79), (100,160)]:
            with self.assertRaises(RuntimeError):
                SessionGate(100).check(now, mem)
        gate.close()
        with self.assertRaises(RuntimeError):
            gate.check(11, 160)
