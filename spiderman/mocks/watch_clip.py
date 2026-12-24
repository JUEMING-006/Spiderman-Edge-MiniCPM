"""A synthetic, unoccupied room. No real camera observations."""


def room(seconds):
    from PIL import Image, ImageDraw

    if 15 <= seconds < 19:
        return Image.new("RGB", (640, 480), "#080808")
    light = 72 if 5 <= seconds < 10 else -46 if 25 <= seconds < 30 else 0
    def color(*channels):
        return tuple(max(0, min(255, v + light)) for v in channels)

    frame = Image.new("RGB", (640, 480), color(85, 112, 136))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((0, 324, 640, 480), fill=color(136, 110, 84))
    draw.rectangle((60, 45, 345, 256), fill=color(44, 55, 67))
    for x in (69, 207):
        for y in (54, 155):
            draw.rectangle((x, y, x+128, y+92), fill=color(155, 184, 199))
    draw.rectangle((370, 178, 594, 346), fill=color(37, 44, 59))
    draw.rectangle((380, 188, 584, 335), fill=color(75, 92, 107))
    draw.rounded_rectangle((420, 367, 558, 389), radius=5, fill=color(49, 59, 67))
    for i, rgb in enumerate(((50, 92, 96), (168, 111, 58), (116, 73, 74))):
        draw.rounded_rectangle((90+10*i, 350-23*i, 252+10*i, 372-23*i),
                              radius=5, fill=color(*rgb))
    return frame


def interference(kind):
    """Illustrative negatives only. These shapes are not camera observations."""
    from PIL import Image, ImageDraw, ImageFilter

    for index in range(24):
        picture = room(0)
        if 7 <= index < 16:
            overlay = Image.new("RGBA", picture.size)
            draw = ImageDraw.Draw(overlay)
            if kind == "reflection":
                x = 92 + index * 7
                draw.ellipse((x, 110, x+65, 190), fill=(255, 255, 240, 245))
            elif kind == "screen":
                draw.rectangle((380, 188, 584, 335), fill=(255, 60+index*8, 20, 255))
            elif kind == "steam":
                for i in range(5):
                    y = 300 - i*30 - index*3
                    draw.ellipse((280+i*5, y, 332+i*6, y+64), fill=(250, 250, 250, 150))
                overlay = overlay.filter(ImageFilter.GaussianBlur(14))
            else:
                raise ValueError("unknown interference")
            picture.paste(overlay, mask=overlay)
        yield index/6, picture
