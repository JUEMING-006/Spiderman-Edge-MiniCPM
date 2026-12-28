"""Bounded camera process for an explicitly authorized O5 audio session."""
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from collections import deque


def cmm_free():
    with open('/proc/ax_proc/mem_cmm_info', 'rb') as f:
        for line in f:
            match = re.search(rb'remain=(\d+)KB', line)
            if match:
                return int(match[1])//1024
    raise RuntimeError('unknown CMM')


def may_start(*, official, audio, private, memory, cmm, busy):
    return official and audio and not private and memory >= 160 and cmm >= 200 and busy


def official_owner(pid, binary, proc=Path('/proc')):
    """The desktop wrapper may own busy, but only while parenting the real O5."""
    owner = proc/str(pid)
    if pid <= 1:
        return False
    if (owner/'exe').samefile(binary):
        return True
    if ((owner/'cwd').resolve() != Path('/maixapp/apps/map_omni_cam2')
            or (owner/'comm').read_text().strip() != 'python3'
            or b'map_omni_cam2' not in (owner/'cmdline').read_bytes()):
        return False
    for child in proc.glob('[0-9]*'):
        try:
            if not (child/'exe').samefile(binary):
                continue
            for _ in range(8):
                parent = (child/'stat').read_text().rsplit(') ',1)[1].split()[1]
                if parent == str(pid):
                    return True
                if parent in ('0','1'):
                    break
                child = proc/parent
        except (OSError,IndexError):
            continue
    return False


class VisionState:
    def __init__(self):
        self.latest = None
        self.frames = self.max_gap = self.first = self.last = 0
        self.cost = deque(maxlen=600)
        self.cover_frames = self.ready = self.events = 0

    def frame(self, at, now, ready, covered, detect, cost, events=0):
        if not 0 <= now-at <= 1500 or at <= self.last or not 0 <= detect <= cost+2:
            raise ValueError('invalid vision sample')
        if self.last:
            self.max_gap = max(self.max_gap, at-self.last)
        else:
            self.first = at
        self.last = at
        self.frames += 1
        self.cost.append((detect,cost))
        self.ready += int(ready)
        self.cover_frames += int(covered)
        self.events += events
        self.latest = (at,ready,covered)

    def describe(self, now):
        sample = self.latest
        if not sample or not 0 <= now-sample[0] <= 1500:
            return '无有效新帧，当前值守状态未知'
        if sample[2]:
            return '本地检测中，疑似遮挡，需核实'
        return '本地检测已设防' if sample[1] else '本地检测中，环境待校准'

    def stats(self):
        rows = list(self.cost)
        index = max(0,(len(rows)*95+99)//100-1)
        return dict(frames=self.frames, ready=self.ready, cover=self.cover_frames, events=self.events,
                    gap=self.max_gap, duration=self.last-self.first,
                    p95=[sorted(col)[index] for col in zip(*rows)])

    def stop(self):
        self.latest = None


class CameraTrial:
    """One start only, no writes to the vendor busy marker. Only aggregate IPC."""
    def __init__(self, source, lease, permitted, memory):
        self.source, self.lease, self.permitted, self.memory = source, lease, permitted, memory
        self.state = VisionState()
        self.process = self.fd = None
        self.stage = self.low_cmm = self.rss = 0
        self.reason = 'idle'
        self.pending = b''
        self.next_check = 0

    def start(self):
        if self.reason != 'idle':
            return False
        token = self.lease()
        self.low_cmm = cmm_free()
        if not may_start(official=bool(token), audio=bool(token), private=not self.permitted(),
                         memory=self.memory(), cmm=self.low_cmm, busy=bool(token)):
            return False
        self.token = token
        self.fd, output = os.pipe()
        os.set_blocking(self.fd,False)
        try:
            self.process = subprocess.Popen(
                [sys.executable, '-I','-B','-u','-c', self.source.decode(),
                 str(output),str(token[0]),str(token[1])],
                pass_fds=(output,), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise
        finally:
            os.close(output)
        self.reason = 'running'
        self.tick = time.monotonic()
        return True

    def drain(self):
        try:
            chunk = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        self.pending += chunk
        if len(self.pending)>8192:
            raise ValueError
        while b'\n' in self.pending:
            row,self.pending = self.pending.split(b'\n',1)
            self.stage,*values = map(int,row.split())
            if self.stage == 4:
                self.tick = time.monotonic()
                self.state.frame(values[0],round(self.tick*1000),*values[1:])

    def step(self):
        if self.reason != 'running':
            return
        try:
            self.drain()
            now = time.monotonic()
            if self.process.poll() is not None:
                return self.stop('exited')
            if now-self.tick > (3 if self.state.frames else 25):
                return self.stop('timeout')
            if now < self.next_check:
                return
            self.next_check = now + .45
            if not self.permitted() or self.lease() != self.token:
                return self.stop('session_end')
            self.low_cmm = min(self.low_cmm,cmm_free())
            if self.memory()<100 or self.low_cmm<64:
                return self.stop('low_memory')
            status = Path('/proc',str(self.process.pid),'status').read_text()
            peak = re.search(r'VmHWM:\s+(\d+)',status)
            if peak:
                self.rss = max(self.rss,int(peak[1]))
        except Exception:
            self.stop('invalid')

    def stop(self, reason='manual'):
        self.state.stop()
        if self.reason != 'running':
            return
        self.reason = reason
        p = self.process
        try:
            p.stdin.close()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=2)
            try:
                self.drain()
            except (OSError,ValueError):
                self.reason = 'invalid'
        finally:
            os.close(self.fd)
            self.state.stop()

    def stats(self):
        return dict(**self.state.stats(), stage=self.stage, reason=self.reason, cmm_min=self.low_cmm,
                    vision_peak_kib=self.rss, exit=self.process.poll() if self.process else None)
