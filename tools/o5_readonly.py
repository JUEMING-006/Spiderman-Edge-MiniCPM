"""P4 foreground-only O5 tools. No media, service startup, command or model API."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import sqlite3
import stat
import time

if __package__:
    from board.edge.permissions import Access
    from spiderman.security.validate import validate_report
    from tools.o5_studio_probe import StudioProbe, official_peer
else:
    # The session runner sends the shared HTTP adapter before this source.
    import sys
    sys.path[:0] = ['/maixapp/apps/spiderman_edge', '/maixapp/apps/spiderman_edge/edge-im.zip']
    from permissions import Access
    from security_validate import validate_report


def _safe(path, directory=False, private=False):
    info = path.lstat()
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise PermissionError
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022)):
        raise PermissionError
    return info


def _read(path, private=False):
    info = _safe(path, private=private)
    with path.open('rb') as f:
        if not os.path.samestat(info, os.fstat(f.fileno())):
            raise PermissionError
        raw = f.read(65537)
    if len(raw) > 65536:
        raise ValueError
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError
    return result


def _check_time(ms, now):
    if type(ms) is not int or not 1577836800000 <= ms <= now:
        raise ValueError
    return ms


def _when(ms, now):
    stamp = datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=8)))
    age = '，已超过24小时' if now-ms > 86400000 else ''
    return stamp.strftime('北京时间%Y年%m月%d日%H点%M分') + age


class StudioReader:
    """Only read while the independent application is stopped and locked out."""
    def __init__(self, home, runtime, guard, clock=lambda: time.time_ns()//1000000):
        self.home, self.runtime, self.guard, self.clock = home, runtime, guard, clock
        with guard():
            self._scope = self._authorize()

    def _authorize(self):
        _safe(self.home, directory=True, private=True)
        settings = _read(self.home/'settings.json', private=True)
        _safe(self.home/'access.json', private=True)
        access = Access(self.home, settings)
        if access.error or access.policy.privacy:
            raise PermissionError
        return access.binding, settings['source_id']

    def query(self, path):
        with self.guard():
            if self._scope != self._authorize():
                raise PermissionError
            available, wifi = self.runtime()
            if available < 80:
                raise RuntimeError
            now = self.clock()
            if path == '/device':
                return self._device(available, wifi)
            if path == '/history':
                return self._history(now)
            if path == '/computer':
                return self._computer(now)
            raise ValueError

    def _device(self, available, wifi):
        route = '有无线默认路由' if wifi else '未见无线默认路由'
        return f'松果设备正在运行，工作室应用未运行，值守和飞书连接已暂停。{route}，可用内存约{int(available)}兆。'

    def _history(self, now):
        binding, source = self._scope
        root = self.home/'incidents'
        _safe(root, directory=True)
        folder = root/hashlib.sha256(binding.encode()).hexdigest()[:32]
        _safe(folder, directory=True)
        latest = None
        kinds = {'fire':'疑似火焰', 'smoke':'疑似烟雾'}
        with os.scandir(folder) as items:
            for index, item in enumerate(items):
                if index >= 110:
                    raise ValueError
                if not re.fullmatch(r'INC-[0-9a-f]{8}', item.name):
                    continue
                parent = folder/item.name
                _safe(parent, directory=True)
                m = _read(parent/'manifest.json')
                if (m['version'] != 'incident-v1' or m['source'] != source or m['id'] != item.name
                        or m['kind'] not in kinds or m['state'] not in
                        ('candidate','transient','confirmed','recovering','recovered','ended')):
                    raise ValueError
                last = _check_time(m['last_seen_ms'], now)
                _check_time(m['first_observed_ms'], last)
                if latest is None or last > latest[0]:
                    latest = last, kinds[m['kind']]
        if latest is None:
            return '本地烟火留证暂无记录，其他异常和当前情况未知。'
        return f'仅查烟火历史留证。最后一次观察到{latest[1]}在{_when(latest[0], now)}。需人工核实，当前情况未知。'

    def _computer(self, now):
        folder = self.home/'security-lan'
        _safe(folder, directory=True)
        db = folder/'control.sqlite'
        if _safe(db).st_size > 64*1024*1024:
            raise ValueError
        for suffix in ('-wal', '-journal'):
            try:
                if _safe(folder/(db.name+suffix)).st_size:
                    raise RuntimeError
            except FileNotFoundError:
                pass
        uri = db.resolve().as_uri()+'?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as con:
            con.execute('PRAGMA query_only=ON')
            con.execute('PRAGMA trusted_schema=OFF')
            deadline = time.monotonic()+0.25
            con.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            rows = con.execute("""SELECT last_checked_at_ms,
                CASE WHEN length(CAST(last_report_json AS BLOB)) <= 131072
                     THEN last_report_json END FROM devices LIMIT 9""").fetchall()
        if len(rows) > 8:
            raise ValueError
        return self._summary(rows, now)

    @staticmethod
    def _summary(rows, now):
        reports = []
        for ms, raw in rows:
            if ms is None and raw is None:
                continue
            _check_time(ms, now)
            report = validate_report(json.loads(raw))
            events = report['events']
            if report['checked_at_ms'] != ms or any(e['source']=='security-lab' for e in events):
                raise ValueError
            for e in events:
                _check_time(e['observed_at_ms'], now)
            warning = sum(e['severity'] in ('warning', 'critical') for e in events)
            critical = sum(e['severity']=='critical' for e in events)
            unknown = sum(e['status']=='unknown' for e in events)
            if report['summary'] != dict(events=len(events), warning=warning, critical=critical,
                                         unknown=unknown, normal=not (warning or unknown)):
                raise ValueError
            reports.append((ms, warning, critical, unknown, bool(report['limitations'])))
        if not reports:
            return '未找到电脑历史检查报告，当前状态未知。'
        ms, warn, crit, unknown, limited = max(reports, key=lambda r: r[0])
        scope = '多台电脑中最新一份' if len(rows)>1 else '电脑上次'
        note = '检查范围有限。' if limited else ''
        return (f'{scope}历史报告，{_when(ms, now)}，提醒{warn}项，其中高风险{crit}项，'
                f'未知{unknown}项。{note}当前状态未知，不能据此判断是否被攻击。')


class StudioTools(StudioProbe):
    paths = {
        '/device': ('studio_device', '查询松果设备当前运行、值守和内存状态。'),
        '/history': ('studio_history', '查询工作室最近一次异常的类别和时间，仅覆盖烟火历史留证。'),
        '/computer': ('studio_computer', '查询电脑最近一次安全检查的报告时间和风险统计，仅历史报告。'),
    }

    def __init__(self, reader, owner=official_peer, clock=time.monotonic):
        self.reader, self.clock = reader, clock
        self.deadline = clock()+600
        self.calls = []
        super().__init__(owner)

    def specs(self):
        result = []
        for path, (name, description) in self.paths.items():
            result.append(dict(super().spec(), name=name, description=description+'无参数。只读本次结果，不可用就说明。',
                               url=f'http://127.0.0.1:{self.address[1]}{path}'))
        return result

    def answer(self, path):
        now = self.clock()
        if now >= self.deadline or len(self.calls) >= 12:
            return 403, {}, True
        if len(self.calls) >= 3 and now-self.calls[-3] < 3:
            return 429, {}, True
        self.calls.append(now)
        try:
            result = self.reader.query(path)
        except (KeyError, ValueError, TypeError, RuntimeError, OSError, sqlite3.Error, OverflowError):
            return 503, {'error':'暂不可用'}, True
        if self.clock() >= self.deadline:
            return 403, {}, True
        return 200, {'answer': result}, True
