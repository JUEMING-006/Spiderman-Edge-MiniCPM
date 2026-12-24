"""Live, synthetic media source and a non-recording speaker meter."""
from math import sin

from .watch_clip import room


def scene(seconds):
    from PIL import ImageDraw
    image = room(seconds % 15)
    draw = ImageDraw.Draw(image)
    x = round(305 + 220*sin(seconds))
    draw.ellipse((x, 394, x+38, 432), fill="#fdd670")
    draw.text((396, 225), f"DEMO  {seconds:05.1f}s", font_size=22, fill="white")
    return image


class Meter:
    def __init__(self):
        self.playing = False
        self.samples = 0

    def write(self, pcm):
        self.playing = True
        self.samples += len(pcm)//2

    def stop(self):
        self.playing = False
