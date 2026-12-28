"""P5. One bounded headless query session alongside the stock audio foreground."""
import sqlite3
import time
from contextlib import closing, contextmanager
from queue import Empty

if __package__:
    from board.edge import security_lan as lan
    from board.edge.service import Link, Commands, Menu
    from tools.o5_readonly import StudioReader, StudioTools, _safe, _read
else:
    # The USB runner sends the P4 modules first. No UI or Maix runtime is loaded.
    import security_lan as lan
    from service import Link, Commands, Menu


class SessionGate:
    """A stopped or expired session cannot become valid again."""
    def __init__(self, deadline):
        self.deadline = deadline
        self.closed = False

    def check(self, now, available):
        if self.closed or now >= self.deadline or available < 80:
            self.close()
            raise RuntimeError('session unavailable')

    def close(self):
        self.closed = True


class PassiveStore:
    """Preserve device authentication and telemetry. Never deliver queued work."""
    def __init__(self, store):
        self.authenticate = store.authenticate
        self.heartbeat = store.heartbeat
        self.store_report = store.store_report

    def pending_commands(self, device_id):
        return []


class PassiveHandler(lan._Handler):
    routes = ('/api/v1/agent/heartbeat', '/api/v1/agent/report')

    def _dispatch(self, method):
        if (method != 'POST' or self.path not in self.routes
                or not self.server.service.permitted()):
            self.send_error(403)
            return
        super()._dispatch(method)


class PassiveLan(lan.SecurityLanService):
    """Use the existing board certificate and trusted Wi-Fi transport only."""
    def __init__(self, folder, permitted, **options):
        _safe(folder, directory=True)
        _safe(folder/'control.sqlite')
        _safe(folder/'lan-identity.pem', private=True)
        super().__init__(folder, secure=True, **options)
        self.permitted = permitted
        self.store = PassiveStore(self.store)

    def _serve(self, server, udp):
        server.RequestHandlerClass = PassiveHandler
        super()._serve(server, udp)


class BackgroundReader(StudioReader):
    def __init__(self, home, runtime, guard, link, lan_running, clock=lambda: time.time_ns()//1000000):
        self.link = link
        self.lan_running = lan_running
        self.since = clock()
        self.vision = None
        super().__init__(home, runtime, guard, clock)

    def _device(self, available, wifi):
        status = '飞书已连接' if self.link.connected() else '飞书未连接'
        pc = '电脑服务运行中' if self.lan_running() else '电脑服务不可用'
        visual = self.vision.describe(round(time.monotonic()*1000)) if self.vision else '未设防，相机关闭'
        return f'工作室后台运行中，{status}，{pc}。{visual}。可用内存约{int(available)}兆。'

    def _computer(self, now):
        folder = self.home/'security-lan'
        _safe(folder, directory=True)
        db = folder/'control.sqlite'
        if _safe(db).st_size > 64*1024*1024:
            raise ValueError
        for ext in ('-wal', '-shm', '-journal'):
            try:
                _safe(folder/(db.name+ext))
            except FileNotFoundError:
                pass
        # A running writer may have committed to the WAL. Read a single snapshot,
        # without immutable=1, then close it before validating or speaking.
        with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro', uri=True, timeout=.05)) as con:
            con.execute('PRAGMA query_only=ON')
            con.execute('PRAGMA trusted_schema=OFF')
            deadline = time.monotonic()+.25
            con.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            rows = con.execute("""SELECT last_checked_at_ms,
                CASE WHEN length(CAST(last_report_json AS BLOB)) <= 131072
                     THEN last_report_json END, last_seen_at_ms FROM devices LIMIT 9""").fetchall()
        count = sum(type(ts) is int and self.since <= ts <= now and now-ts <= 15000
                    for _, _, ts in rows)
        notice = f'近15秒收到心跳{count}台。' if count else '未见新心跳。'
        if not self.lan_running():
            notice = '心跳服务已暂停。'
        return notice + self._summary([(ms, raw) for ms, raw, _ in rows], now)


class QueryMenu(Menu):
    def card(self, code):
        card = super().card(code)
        card['header']['title']['content'] = '工作室 · 语音共存'
        buttons = card['elements'][1]['actions']
        for button, title in zip(buttons, ('状态', '留证', '电脑')):
            button['text']['content'] = title
        card['elements'][-1]['elements'][0]['content'] = '本次会话只读 · 不留图、不传图'
        return card


class QueryInbox:
    """Only dispatch signed private queries. Never download voice or run actions."""
    routes = {'状态':'/device', '异常':'/history', '设备安全':'/computer'}

    def __init__(self, link, commands, reader, deadline):
        self.link, self.commands, self.reader = link, commands, reader
        self.deadline = deadline
        self.count = 0

    def poll(self, now):
        link = self.link
        if not link.connected() or time.monotonic() >= self.deadline:
            return
        generation = link.output.disconnects
        if generation != link.generation:
            link.generation = generation
            link.sent_menu = link.status_message_id = None
        try:
            received, payload = link.inbox.get_nowait()
        except Empty:
            return
        if received != generation:
            return
        self.commands.started = max(self.commands.started, link.output.reconnected_at)
        sent = link.sent_menu
        text = self.commands.take(payload, now, epoch=0,
                                  sent=sent if sent and sent.generation == generation else None)
        if not isinstance(text, str) or text not in self.routes:
            return
        try:
            answer = self.reader.query(self.routes[text])
        except PermissionError:
            raise
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error):
            answer = '查询暂不可用，请稍后再试。'
        if generation != link.output.disconnects or time.monotonic() >= self.deadline:
            return
        patch = payload['header']['event_type']=='card.action.trigger'
        if link.send(QueryMenu(answer, tuple(self.routes), 0, version='edge-v3',
                               deadline=self.deadline, patch=patch)):
            self.count += 1


class WatchSession:
    """Own one workroom lock and one SDK client for the entire worker lifetime.

    Link uses daemon threads. Run in a dedicated process and exit it after close.
    """
    def __init__(self, home, runtime, ttl=600):
        self.home = home
        self.runtime = runtime
        self.gate = SessionGate(time.monotonic()+min(600, ttl))
        self.commands = self.lan = self.tools = None
        self.link = self.reader = self.inbox = None
        self._lock = None
        self.low = runtime()[0]
        self.started = self.last = time.monotonic()
        self.gap = 0
        self.polls = 0
        self.online_since = None

    @contextmanager
    def guard(self):
        self.gate.check(time.monotonic(), self.runtime()[0])
        if self._lock is None or self._lock.closed:
            raise RuntimeError
        import os
        if not os.path.samestat(os.fstat(self._lock.fileno()), _safe(self.home/'running.lock')):
            raise PermissionError
        yield

    def permitted(self):
        try:
            with self.guard():
                return self.reader._scope == self.reader._authorize()
        except Exception:
            return False

    def open(self):
        import fcntl
        _safe(self.home, directory=True, private=True)
        _safe(self.home/'running.lock')
        self._lock = (self.home/'running.lock').open('rb')
        fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = _read(self.home/'settings.json', private=True)
        self.link = Link(config['chat_id'])
        self.reader = BackgroundReader(self.home, self.runtime, self.guard, self.link,
                                       lambda: bool(self.lan and self.lan.running))
        self.commands = Commands(config, ':memory:', time.time_ns()//1000000)
        self.inbox = QueryInbox(self.link, self.commands, self.reader, self.gate.deadline)
        self.tools = StudioTools(self.reader)
        self.tools.deadline = self.gate.deadline
        self.lan = PassiveLan(self.home/'security-lan', self.permitted)
        self.lan.start()
        self.link.start(config)
        self.last = time.monotonic()

    def step(self):
        now = time.monotonic()
        self.gap = max(self.gap, now - self.last)
        self.polls += 1
        self.last = now
        self.low = min(self.low, self.runtime()[0])
        self.gate.check(now, self.low)
        if self.link.failed or not self.lan.running:
            raise RuntimeError('service unavailable')
        if self.polls % 10 == 1 and not self.permitted():
            raise PermissionError
        if not self.link.connected():
            self.online_since = None
        elif self.online_since is None:
            self.online_since = now
        self.inbox.poll(time.time_ns()//1000000)

    def stats(self):
        return dict(online=self.link.connected(), lan=self.lan.running, replies=self.inbox.count,
                    accepted=self.link.last_send == 'accepted', online_ms=self.link.online_ms,
                    reconnects=self.link.generation, low_mib=self.low, ticks=self.polls,
                    gap_ms=round(self.gap*1000), audit=self.tools.audit())

    def close(self):
        self.gate.close()
        try:
            if self.link:
                self.link.failed = True
            if self.tools:
                self.tools.close()
        finally:
            try:
                if self.lan:
                    self.lan.stop()
            finally:
                if self.commands:
                    self.commands.db.close()
                if self._lock:
                    self._lock.close()
