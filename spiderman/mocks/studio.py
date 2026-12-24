"""Synthetic camera frames. Scenario labels are injected, never inferred."""
from math import sin

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from .room import room


def scene(seconds, kind="normal"):
    im = room().copy()
    d = ImageDraw.Draw(im)
    # Moving trace on the foreground computer screen.
    d.line([(314+i, 240+i*.30-6*sin(seconds*3+i*.15)) for i in range(94)],
           fill="#bfe4d8", width=1)
    if kind == "cover":
        im = ImageEnhance.Brightness(im.filter(ImageFilter.GaussianBlur(18))).enhance(.09)
    elif kind == "window":
        box = (0, 0, 128, 192)
        im.paste(ImageEnhance.Brightness(im.crop(box)).enhance(2.3), box)
    elif kind in ("up", "down"):
        im = ImageEnhance.Brightness(im).enhance(1.42 if kind=="up" else .38)
    elif kind == "person":
        for x in (130,410):
            d.ellipse((x-42,154,x+42,241), "#384659")
            d.rounded_rectangle((x-79,242,x+79,562), 50, "#384659")
            d.rectangle((x-86,146,x+86,478), outline="#84ebca", width=3)
    elif kind == "fire":
        for i in range(4):
            x = 480+i*23
            y = int(275+24*sin(seconds*5+i))
            d.polygon([(x,392),(x+9,y),(x+38,392)], "#e75c2c")
            d.polygon([(x+8,392),(x+16,y+42),(x+30,392)], "#ffce56")
    elif kind == "smoke":
        overlay = Image.new("RGBA", im.size)
        for i in range(10):
            x = int(487+25*sin(seconds+i))
            y = 300-24*i
            ImageDraw.Draw(overlay).ellipse((x,y,x+96,y+103), (220,222,222,200))
        overlay = overlay.filter(ImageFilter.GaussianBlur(16))
        im.paste(overlay, mask=overlay)
    return im
