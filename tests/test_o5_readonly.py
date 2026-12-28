import hashlib
import http.client
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path

from board.edge.permissions import Access, Policy
from tools.o5_readonly import StudioReader, StudioTools

NOW = 1780000000000


class ReadOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.home.chmod(0o700)
        self.settings = dict(source_id='private', app_id='a', tenant_key='b', chat_id='c', open_id='d')
        self.save('settings.json', self.settings)
        self.access = Access(self.home, self.settings)
        self.access.save(Policy())
        self.folder = self.home/'incidents'/hashlib.sha256(self.access.binding.encode()).hexdigest()[:32]
        self.folder.mkdir(parents=True)
        self.db = self.home/'security-lan'/'control.sqlite'
        self.db.parent.mkdir()
        self.reader = StudioReader(self.home, lambda: (210, True), nullcontext, lambda: NOW)

    def save(self, path, value):
        path = self.home/path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(value), encoding='utf8')
        path.chmod(0o600)

    def incident(self, **changes):
        data = dict(version='incident-v1', id='INC-12345678', kind='fire', source='private',
                    state='recovered', first_observed_ms=NOW-7000, last_seen_ms=NOW-3000,
                    display_state='private')
        data.update(changes)
        self.save(self.folder/data['id']/'manifest.json', data)

    def report(self, source='network', **changes):
        event = dict(version='security-v1', event_id='SEC-12345678', observed_at_ms=NOW-5000,
                     source=source, event_type='new_listening_port', status='suspected',
                     severity='critical', summary='private', evidence={'port': 54321}, limitations=[])
        data = dict(version='security-v1', checked_at_ms=NOW-5000, events=[event], limitations=[],
                    summary=dict(normal=False, warning=1, events=1, critical=1, unknown=0))
        data.update(changes)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS devices(last_checked_at_ms, last_report_json)')
            db.execute('INSERT INTO devices VALUES(?,?)', (data['checked_at_ms'], json.dumps(data)))
            db.commit()

    def test_device_is_not_cached(self):
        self.assertIn('未运行', self.reader.query('/device'))
        self.reader.runtime = lambda: (35, True)
        with self.assertRaises(RuntimeError):
            self.reader.query('/device')

    def test_history_scoped_and_expired(self):
        self.assertIn('无记录', self.reader.query('/history'))
        self.incident()
        self.incident(id='INC-00000000', kind='smoke', last_seen_ms=NOW-800)
        answer = self.reader.query('/history')
        self.assertIn('疑似烟雾', answer)
        self.assertNotIn('private', answer)
        self.assertNotIn('INC-', answer)
        self.incident(id='INC-00000000', source='foreign')
        with self.assertRaises(ValueError):
            self.reader.query('/history')

    def test_old_and_invalid(self):
        self.incident(last_seen_ms=NOW-90000000, first_observed_ms=NOW-91000000)
        self.assertIn('超过24小时', self.reader.query('/history'))
        for change in [dict(last_seen_ms=NOW+1), dict(kind='private'), dict(version='x')]:
            self.incident(**change)
            with self.assertRaises(ValueError):
                self.reader.query('/history')

    def test_report_no_writes_or_metadata(self):
        self.report()
        before = self.db.read_bytes()
        answer = self.reader.query('/computer')
        self.assertIn('提醒1项', answer)
        self.assertIn('历史', answer)
        for item in ['private', '54321', '12345678']:
            self.assertNotIn(item, answer)
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual([self.db], list(self.db.parent.iterdir()))
        Path(str(self.db)+'-wal').write_bytes(b'active')
        with self.assertRaises(RuntimeError):
            self.reader.query('/computer')

    def test_no_db_created(self):
        with self.assertRaises(OSError):
            self.reader.query('/computer')
        self.assertFalse(self.db.exists())

    def test_invalid_summary(self):
        self.report(events=[])
        with self.assertRaises(ValueError):
            self.reader.query('/computer')

    def test_lab_report_cannot_become_real(self):
        self.report(source='security-lab')
        with self.assertRaises(ValueError):
            self.reader.query('/computer')

    def test_multi_pc_only_latest(self):
        self.report(checked_at_ms=NOW-90000000)
        self.report()
        answer = self.reader.query('/computer')
        self.assertIn('多台', answer)
        self.assertNotIn('超过24小时', answer)
        self.assertIn('提醒1项', answer)

    def test_busy_application_and_missing_grant_block_every_tool(self):
        def busy():
            raise BlockingIOError
        self.reader.guard = busy
        for path in StudioTools.paths:
            with self.assertRaises(BlockingIOError):
                self.reader.query(path)
        self.reader.guard = nullcontext
        (self.home/'access.json').unlink()
        for path in StudioTools.paths:
            with self.assertRaises(FileNotFoundError):
                self.reader.query(path)

    def test_session_call_budget(self):
        now = [0]
        service = StudioTools(self.reader, clock=lambda: now[0])
        self.addCleanup(service.close)
        for _ in range(12):
            self.assertEqual(200, service.answer('/device')[0])
            now[0] += 4
        self.assertEqual(403, service.answer('/device')[0])

    def test_denies_privacy_and_binding_changes(self):
        self.access.save(Policy(privacy=True))
        with self.assertRaises(PermissionError):
            self.reader.query('/device')
        self.settings.update(chat_id='other')
        Access(self.home, self.settings).save(Policy())
        self.save('settings.json', self.settings)
        with self.assertRaises(PermissionError):
            self.reader.query('/history')

    def test_http_guards(self):
        now = [0]
        probe = StudioTools(self.reader, owner=lambda *_: True, clock=lambda: now[0])
        self.addCleanup(probe.close)
        probe.start()
        specs = probe.specs()
        self.assertEqual(3, len(specs))
        self.assertTrue(all(s['foreground'] and not s['background'] for s in specs))

        def send(path='/device', data=b'{}'):
            with closing(http.client.HTTPConnection(*probe.address, timeout=2)) as c:
                headers = dict(specs[0]['headers'], **{'Content-Type':'application/json'})
                c.request('POST', path, data, headers)
                r = c.getresponse()
                self.assertNotIn(b'private', r.read())
                return r.status
        self.assertEqual(404, send('/studio'))
        self.assertEqual(400, send(data=b'{"exec":1}'))
        self.assertEqual(200, send())
        self.assertEqual(200, send('/history'))
        self.assertEqual(503, send('/computer'))
        self.assertEqual(429, send())
        now[0] += 601
        self.assertEqual(403, send())
        self.assertNotIn('private', str(probe.audit()))
