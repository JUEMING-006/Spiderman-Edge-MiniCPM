"""Generate the original Spiderman-Edge brand assets with Pillow.

The mark combines a faceted modular S-path (AI/edge inference) with an angular
guardian frame (private watch/security). It references broad visual traits of
StepFun and Kali without using either company's logo, dragon, or trademark art.
"""
from hashlib import sha256
from io import BytesIO
from functools import lru_cache
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "branding"
OUT.mkdir(parents=True, exist_ok=True)

DARK = "#07111F"
INK = "#0B1526"
WHITE = "#F4F8FF"
MUTED_DARK = "#91A4BC"
MUTED_LIGHT = "#52657D"
CYAN = "#35D0FF"
BLUE = "#4D7CFE"
VIOLET = "#9B5CFF"
MINT = "#41F0B0"
AMBER = "#FFC271"

SHIELD = [(128, 14), (224, 65), (224, 154), (128, 242), (32, 154), (32, 65)]
MODULES = [
    ([(76, 63), (139, 43), (160, 62), (97, 82)], (CYAN, BLUE)),
    ([(149, 57), (171, 76), (151, 96), (129, 77)], (BLUE, VIOLET)),
    ([(77, 111), (160, 91), (181, 111), (98, 131)], (VIOLET, BLUE)),
    ([(91, 136), (113, 155), (93, 175), (71, 156)], (BLUE, MINT)),
    ([(105, 170), (181, 149), (202, 169), (126, 190)], (MINT, CYAN)),
]
CORNERS = [
    [(51, 91), (51, 72), (72, 58)],
    [(205, 165), (205, 184), (184, 198)],
]


def _font(size, bold=False, chinese=False):
    names = (["msyh.ttc"] if chinese else ["segoeuib.ttf" if bold else "segoeui.ttf"])
    for name in names:
        path = Path("C:/Windows/Fonts") / name
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


@lru_cache(maxsize=32)
def _gradient(size, stops, diagonal=True):
    base = 384
    w = h = base
    image = Image.new("RGB", (w, h))
    pix = image.load()
    count = max(1, len(stops) - 1)
    for y in range(h):
        for x in range(w):
            t = (x / max(1, w - 1) + y / max(1, h - 1)) / 2 if diagonal else x / max(1, w - 1)
            t = min(1.0, max(0.0, t)) * count
            index = min(count - 1, int(t))
            local = t - index
            a, b = stops[index], stops[index + 1]
            av = tuple(int(a[i:i + 2], 16) for i in (1, 3, 5))
            bv = tuple(int(b[i:i + 2], 16) for i in (1, 3, 5))
            pix[x, y] = tuple(round(av[i] + (bv[i] - av[i]) * local) for i in range(3))
    return image.resize(size, Image.Resampling.BILINEAR)


def _polygon(canvas, points, stops, scale=1):
    pts = [(round(x * scale), round(y * scale)) for x, y in points]
    mask = Image.new("L", canvas.size)
    ImageDraw.Draw(mask).polygon(pts, fill=255)
    grad = _gradient(canvas.size, stops)
    canvas.paste(grad, (0, 0), mask)


def _symbol(canvas, scale=1, transparent=True):
    if not transparent:
        bg = _gradient(canvas.size, (DARK, "#101E33"))
        mask = Image.new("L", canvas.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, canvas.width - 1, canvas.height - 1),
                                               radius=52 * scale, fill=255)
        canvas.paste(bg, (0, 0), mask)
    draw = ImageDraw.Draw(canvas)
    frame = [(round(x * scale), round(y * scale)) for x, y in SHIELD]
    draw.line(frame + [frame[0]], fill=CYAN, width=max(2, round(5 * scale)), joint="curve")
    for points, stops in MODULES:
        _polygon(canvas, points, stops, scale)
    for points in CORNERS:
        pts = [(round(x * scale), round(y * scale)) for x, y in points]
        draw.line(pts, fill=MINT, width=max(2, round(4 * scale)), joint="curve")
    r = 7 * scale
    x, y = 207 * scale, 47 * scale
    draw.ellipse((x - r, y - r, x + r, y + r), fill=AMBER)
    for x, y in ((52, 118), (204, 137), (128, 218)):
        r = 3 * scale
        x, y = x * scale, y * scale
        draw.ellipse((x - r, y - r, x + r, y + r), fill=WHITE)


def _text(canvas, xy, text, font, fill):
    ImageDraw.Draw(canvas).text(xy, text, font=font, fill=fill)


def _gradient_text(canvas, xy, text, font, stops):
    mask = Image.new("L", canvas.size)
    ImageDraw.Draw(mask).text(xy, text, font=font, fill=255)
    canvas.paste(_gradient(canvas.size, stops), (0, 0), mask)


def make_icon(size):
    scale = 4
    canvas = Image.new("RGBA", (256 * scale, 256 * scale), (0, 0, 0, 0))
    _symbol(canvas, scale, transparent=False)
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def make_logo(dark=True, width=1920):
    scale = 4
    canvas = Image.new("RGBA", (960 * scale, 256 * scale), (0, 0, 0, 0))
    _symbol(canvas, scale, transparent=True)
    draw = ImageDraw.Draw(canvas)
    x = 292 * scale
    word_font = _font(47 * scale, bold=True)
    sub_font = _font(18 * scale, chinese=True)
    tag_font = _font(12 * scale, bold=True)
    fg = WHITE if dark else INK
    muted = MUTED_DARK if dark else MUTED_LIGHT
    _text(canvas, (x, 64 * scale), "SPIDERMAN-", word_font, fg)
    prefix_w = draw.textlength("SPIDERMAN-", font=word_font)
    _gradient_text(canvas, (x + prefix_w, 64 * scale), "EDGE", word_font,
                   (CYAN, BLUE, VIOLET, MINT))
    _text(canvas, (x + 2 * scale, 132 * scale), "松果 CAM · 智能值守", sub_font, fg)
    _text(canvas, (x + 2 * scale, 171 * scale), "EDGE VISION  /  PRIVATE WATCH", tag_font, muted)
    return canvas.resize((width, round(width * 256 / 960)), Image.Resampling.LANCZOS)


def svg_document(body, width, height, title):
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">
<title id="title">{title}</title>
<desc id="desc">Original Spiderman-Edge modular edge-vision mark.</desc>
<defs>
  <linearGradient id="aurora" x1="55" y1="45" x2="205" y2="205" gradientUnits="userSpaceOnUse">
    <stop stop-color="{CYAN}"/><stop offset=".34" stop-color="{BLUE}"/>
    <stop offset=".68" stop-color="{VIOLET}"/><stop offset="1" stop-color="{MINT}"/>
  </linearGradient>
  <linearGradient id="bg" x1="0" y1="0" x2="256" y2="256" gradientUnits="userSpaceOnUse">
    <stop stop-color="#101E33"/><stop offset="1" stop-color="{DARK}"/>
  </linearGradient>
  <linearGradient id="word" x1="0" y1="0" x2="1" y2="0">
    <stop stop-color="{CYAN}"/><stop offset=".5" stop-color="{BLUE}"/>
    <stop offset="1" stop-color="{MINT}"/>
  </linearGradient>
</defs>
{body}
</svg>
'''


def svg_symbol(icon=False):
    background = ""
    if icon:
        background = f'<rect width="256" height="256" rx="52" fill="url(#bg)"/>'
    modules = "".join(
        f'<polygon points="{" ".join(f"{x},{y}" for x, y in points)}" fill="url(#aurora)"/>'
        for points, _ in MODULES)
    corners = "".join(
        f'<polyline points="{" ".join(f"{x},{y}" for x, y in points)}" fill="none" stroke="{MINT}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>'
        for points in CORNERS)
    shield = " ".join(f"{x},{y}" for x, y in SHIELD)
    return background + f'''
<polygon points="{shield}" fill="none" stroke="{CYAN}" stroke-width="5" stroke-linejoin="round"/>
{modules}{corners}
<circle cx="207" cy="47" r="7" fill="{AMBER}"/>
<circle cx="52" cy="118" r="3" fill="{WHITE}"/>
<circle cx="204" cy="137" r="3" fill="{WHITE}"/>
<circle cx="128" cy="218" r="3" fill="{WHITE}"/>
'''


def svg_logo(dark=True):
    fg = WHITE if dark else INK
    muted = MUTED_DARK if dark else MUTED_LIGHT
    return svg_document(f'''
<g transform="translate(0 0)">{svg_symbol(False)}</g>
<text x="292" y="112" font-family="Segoe UI, Arial, sans-serif" font-size="47" font-weight="700" letter-spacing="1" fill="{fg}">SPIDERMAN-<tspan fill="url(#word)">EDGE</tspan></text>
<text x="294" y="151" font-family="Microsoft YaHei, PingFang SC, sans-serif" font-size="18" fill="{fg}">松果 CAM · 智能值守</text>
<text x="294" y="184" font-family="Segoe UI, Arial, sans-serif" font-size="12" font-weight="700" letter-spacing="2" fill="{muted}">EDGE VISION / PRIVATE WATCH</text>
''', 960, 256, "Spiderman-Edge")


def save_png(image, name):
    image.save(OUT / name, "PNG", optimize=True)


def main():
    save_png(make_icon(512), "icon-512.png")
    save_png(make_icon(1024), "icon-1024.png")
    save_png(make_logo(True), "logo-dark.png")
    save_png(make_logo(False), "logo-light.png")
    (OUT / "symbol.svg").write_text(svg_document(svg_symbol(False), 256, 256, "Spiderman-Edge symbol"), "utf-8")
    (OUT / "icon.svg").write_text(svg_document(svg_symbol(True), 256, 256, "Spiderman-Edge app icon"), "utf-8")
    (OUT / "favicon.svg").write_text(svg_document(svg_symbol(False), 256, 256, "Spiderman-Edge favicon").replace('width="256" height="256"', 'width="64" height="64"', 1), "utf-8")
    (OUT / "logo-dark.svg").write_text(svg_logo(True), "utf-8")
    (OUT / "logo-light.svg").write_text(svg_logo(False), "utf-8")
    board_icon = make_icon(112)
    board_icon.save(ROOT / "board" / "edge" / "icon.png", "PNG", optimize=True)
    preview = Image.new("RGB", (1600, 900), DARK)
    preview.paste(make_logo(True, 1400), (100, 90), make_logo(True, 1400))
    preview.paste(make_icon(320), (120, 420), make_icon(320))
    light_card = Image.new("RGB", (900, 320), "#F4F8FF")
    light_card.paste(make_logo(False, 820), (40, 70), make_logo(False, 820))
    preview.paste(light_card, (620, 420))
    preview.save(OUT / "preview.png", "PNG", optimize=True)
    manifest = {}
    for path in sorted(OUT.iterdir()):
        if path.is_file() and path.name != "manifest.json":
            data = path.read_bytes()
            manifest[path.name] = {"bytes": len(data), "sha256": sha256(data).hexdigest()}
    (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    print(json.dumps({"assets": len(manifest), "icon": manifest["icon-512.png"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
