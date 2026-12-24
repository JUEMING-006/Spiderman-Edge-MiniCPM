"""Short-lived, single-viewer intercom. No device or web imports."""
import secrets
import time


class Grant:
    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.token = secrets.token_urlsafe(32)
        self.deadline = clock() + 120
        self.used = False
        self.closed = False

    def claim(self, token):
        if (self.closed or self.used or self.clock() >= self.deadline
                or not isinstance(token, str) or not token.isascii()
                or not secrets.compare_digest(self.token, token)):
            raise PermissionError("invalid or expired link")
        self.used = True

    def active(self):
        return self.used and not self.closed and self.clock() < self.deadline

    def revoke(self):
        self.closed = True


class Intercom:
    """One direction at a time. Never buffer or resume interrupted speech."""
    def __init__(self, grant, speaker):
        self.grant, self.speaker = grant, speaker
        self.direction = None
        self.until = self.last = 0
        self.turn = 0

    def tick(self):
        now = self.grant.clock()
        if self.direction and (not self.grant.active() or now >= self.until or now-self.last >= .6):
            self.stop()

    def start(self, direction):
        self.tick()
        if not self.grant.active() or self.direction or direction not in ("phone", "site"):
            return
        self.turn += 1
        self.direction = direction
        self.last = self.grant.clock()
        self.until = self.last + 10
        return self.turn

    def feed(self, turn, direction, pcm):
        self.tick()
        if (not self.direction or self.turn != turn or direction != self.direction
                or not isinstance(pcm, bytes) or not 0 < len(pcm) <= 3200 or len(pcm) % 2):
            return False
        self.last = self.grant.clock()
        if direction == "phone":
            try:
                self.speaker.write(pcm)
            except Exception:
                self.close()
                raise
        return True

    def stop(self):
        previous, self.direction = self.direction, None
        if previous == "phone":
            self.speaker.stop()

    def close(self):
        self.grant.revoke()
        self.stop()
