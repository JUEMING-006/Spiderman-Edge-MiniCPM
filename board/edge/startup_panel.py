"""Small, dependency-light first screen for the board application."""
from PIL import Image, ImageDraw, ImageFont


class StartupPanel:
    """Render a useful first frame before the full monitor is constructed."""

    logical_w, logical_h = 640, 480

    def __init__(self, screen, image):
        self.screen, self.image = screen, image
        self.w, self.h = screen.width(), screen.height()
        self._fonts = {}
        self._phase = None
        self._down = None
        self.privacy = False

    def _font(self, size):
        font = self._fonts.get(size)
        if font is None:
            for path in ("/maixapp/share/font/sans.ttf",
                         "C:/Windows/Fonts/msyh.ttc",
                         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except OSError:
                    continue
            else:
                font = ImageFont.load_default()
            self._fonts[size] = font
        return font

    def _render(self, phase):
        frame = Image.new("RGB", (self.logical_w, self.logical_h), "#06101f")
        draw = ImageDraw.Draw(frame)
        for y in range(0, self.logical_h, 8):
            blue = int(18 + 20 * (1 - abs(y - 220) / 260))
            draw.rectangle((0, y, self.logical_w, y + 8), fill=(4, 13 + blue // 5, 24 + blue))
        draw.ellipse((64, 116, 576, 414), fill="#0a2440", outline="#174b70", width=2)
        draw.arc((148, 138, 492, 392), 205, 345, fill="#5ce6ff", width=5)
        draw.arc((188, 170, 452, 360), 20, 155, fill="#2a9ed0", width=3)
        draw.ellipse((430, 234, 446, 250), fill="#8df6ff")
        draw.text((320, 184), "小巡", anchor="mm", font=self._font(42), fill="#eff8ff")
        draw.text((320, 238), phase, anchor="mm", font=self._font(24), fill="#9edbf1")
        draw.text((320, 36), "按住顶部 1 秒退出", anchor="mm",
                  font=self._font(18), fill="#8ba5bd")
        draw.rectangle((16, 356, 108, 432), fill="#14324b")
        draw.text((62, 394), "已请求" if self.privacy else "隐私", anchor="mm",
                  font=self._font(20), fill="#73e9ff")
        if self.w != self.logical_w or self.h != self.logical_h:
            frame = frame.resize((self.w, self.h))
        return frame

    def show(self, phase="正在准备…"):
        """Submit one frame; repeat calls with the same phase are cheap."""
        if self._phase == phase:
            return
        frame = self._render(phase)
        self.screen.show(self.image.from_bytes(
            self.w, self.h, self.image.Format.FMT_RGB888, frame.tobytes(), copy=True))
        self._phase = phase

    def poll_exit(self, touch, now):
        """Consume only a held top-edge gesture and report an exit request."""
        try:
            point = touch.read()
        except Exception:
            self._down = None
            return False
        if not point:
            self._down = None
            return False
        try:
            x, y, pressed = point[:3]
        except (TypeError, ValueError):
            self._down = None
            return False
        logical_y = y * self.logical_h / max(1, self.h)
        logical_x = x * self.logical_w / max(1, self.w)
        if pressed and 16 <= logical_x <= 108 and 356 <= logical_y <= 432:
            self.privacy = True
        if pressed and 0 <= logical_y < 72 and 0 <= logical_x < 540:
            if self._down is None:
                self._down = now
            return now - self._down >= 1.0
        self._down = None
        return False
