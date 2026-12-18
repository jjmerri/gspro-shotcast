"""Build the RoundLocker logo files in this folder: the SVGs, then the PNGs and favicon from them.

    uv run --with fonttools --with brotli --with resvg-py --with pillow python docs/brand/make.py

The wordmark's small capitals are Barlow Condensed Bold (fonts/, SIL Open Font License) turned
into outlines, so the files need no font. Shapes are in a 1024-unit grid for the monogram (the
locker L is 495 wide, 1024 high) and in wordmark units for the wordmark (cap height 211).
"""
import io
from pathlib import Path

import resvg_py
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.ttLib import TTFont
from PIL import Image

HERE = Path(__file__).resolve().parent
PNG = HERE / "png"
APP = HERE.parents[1] / "commentator"   # the app's copies (app_files)

THEMES = {
    "dark": {"fg": "#ffffff", "acc": "#d4f53c", "bg": "#121715"},
    "light": {"fg": "#121715", "acc": "#4a6a00", "bg": "#f2f4ef"},
}
NAME = "RoundLocker"
# At this size and below the flag turns to noise, so the small version (no flag) takes over.
SMALL_MAX = 32

font = TTFont(HERE / "fonts" / "BarlowCondensed-Bold.woff2")
glyphs = font.getGlyphSet()
scale = 209 / 700


def rr(x, y, w, h, r):
    """A rounded rectangle, for the locker's vents and handle."""
    return (f"M{x + r} {y}H{x + w - r}A{r} {r} 0 0 1 {x + w} {y + r}V{y + h - r}"
            f"A{r} {r} 0 0 1 {x + w - r} {y + h}H{x + r}A{r} {r} 0 0 1 {x} {y + h - r}"
            f"V{y + r}A{r} {r} 0 0 1 {x + r} {y}Z")


def svg(view_box, body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view_box}" '
            f'role="img" aria-label="{NAME}"><title>{NAME}</title>{body}</svg>\n')


def wordmark(theme):
    """ROUND in the letters' color with a flag in the R; LOCKER in the accent, its L a locker."""
    fg, acc = THEMES[theme]["fg"], THEMES[theme]["acc"]
    parts = [
        f'<path fill="{fg}" d="M4 0H62C100 0 123 29 123 71Q123 115 92 135'
        'L123 292Q124 296 120 296H84Q81 296 80 292L52 142V93L107 71L52 49V48'
        'C52 41 42 41 42 48V292Q42 296 38 296H4Q0 296 0 292V4Q0 0 4 0Z"/>',
        f'<path fill="{acc}" d="M52 48L57 50V92L52 94Z"/>',
    ]

    def caps(text, positions, color):
        # Place each letter by its ink's left edge, not the font's advance, to keep the gaps even.
        for ch, left in zip(text, positions, strict=True):
            name = font.getBestCmap()[ord(ch)]
            pen = SVGPathPen(glyphs)
            glyphs[name].draw(pen)
            x = left - font["glyf"][name].xMin * scale
            parts.append(f'<path fill="{color}" transform="translate({x:.3f} 296) '
                         f'scale({scale:.7f} -{scale:.7f})" d="{pen.getCommands()}"/>')

    caps("OUND", [149, 304, 457, 622], fg)
    holes = "".join(rr(9, y, 41, 11, 5.5) for y in (33, 58, 83)) + rr(37, 140, 12, 38, 6)
    parts.append(f'<path transform="translate(774 0)" fill="{acc}" fill-rule="evenodd" '
                 'd="M4 0H55Q59 0 59 4V241H111Q115 241 115 245V292Q115 296 111 296'
                 f'H4Q0 296 0 292V4Q0 0 4 0Z{holes}"/>')
    caps("OCKER", [910, 1063, 1217, 1375, 1517], acc)
    return svg("-1 -1 1641 301", "".join(parts))


def mark_shapes(theme, small=False):
    """The RL monogram: a locker L with an R beside it, a jagged flag flying from the R's bowl.

    The small version drops the flag and has two bigger vents."""
    c = THEMES[theme]
    if small:
        holes = rr(32, 112, 128, 62, 31) + rr(32, 236, 128, 62, 31) + rr(114, 492, 48, 154, 24)
        bowl = "M192 0H357C541 0 541 486 357 486H192ZM232 92V394H310C440 394 440 92 310 92Z"
        flag = ""
    else:
        holes = "".join(rr(29, y, 134, 40, 20) for y in (113, 200, 287)) + rr(123, 484, 36, 132, 18)
        # The flag's gaps in the bowl are 40-unit offsets of its edges, mitered at the fold (x=372).
        bowl = ("M192 0H334C422 0 495 77 495 175.1"
                "L412 151.7V113.7L302.3 90H192Z"
                "M232 354L308.2 324L332 320.8V373.4L495 298.5"
                "C495 409 422 486 357 486H232Z")
        flag = (f'<path fill="{c["acc"]}" d="M232 130H298L372 146V182'
                'L546 231L372 311V275L298 285L232 311Z"/>')
    locker = (f'<path fill="{c["acc"]}" fill-rule="evenodd" '
              f'd="M0 0H192V832H495V1024H0Z{holes}"/>')
    leg = f'<path fill="{c["acc"]}" d="M232 485H357L495 793H368Z"/>'
    return (f'<g transform="scale(0.09765625)">{locker}{leg}'
            f'<path fill="{c["fg"]}" fill-rule="evenodd" d="{bowl}"/>{flag}</g>')


def mark(theme, small=False, pad=14):
    """The monogram alone on a transparent square (the flag may overshoot the locker's width)."""
    side = 100 + 2 * pad
    ox = (side - 48.3) / 2
    return svg(f"0 0 {side} {side}",
               f'<g transform="translate({ox:.2f} {pad})">{mark_shapes(theme, small)}</g>')


def icon(small=False, pad=22):
    """The app icon: the dark monogram on a dark square. Platforms round the corners themselves.
    A bigger `pad` keeps it inside a maskable icon's safe zone with room to spare."""
    side = 128
    s = (side - 2 * pad) / 100
    ox = (side - 48.3 * s) / 2
    return svg(f"0 0 {side} {side}",
               f'<rect width="{side}" height="{side}" fill="{THEMES["dark"]["bg"]}"/>'
               f'<g transform="translate({ox:.2f} {pad}) scale({s:.4f})">'
               f'{mark_shapes("dark", small)}</g>')


def render(text, width, height=None):
    """An SVG as a PNG. Small sizes are drawn big and scaled down, which keeps their edges smooth."""
    draw = max(width, 512)
    big = Image.open(io.BytesIO(bytes(resvg_py.svg_to_bytes(svg_string=text, width=draw)))).convert("RGBA")
    if draw == width:
        return big
    return big.resize((width, height or round(big.height * width / draw)), Image.LANCZOS)


def icon_png(size):
    return render(icon(small=size <= SMALL_MAX), size)


def ico(path, sizes):
    """An .ico with each size drawn for itself (small ones without the flag)."""
    largest, *rest = [icon_png(s) for s in sorted(sizes, reverse=True)]
    largest.save(path, format="ICO", sizes=[(s, s) for s in sizes], append_images=rest)


def app_files():
    """The app's own copies: the tray's icon (the small version: the tray shows it at 16 to 32 px; the
    tray draws its status light on it), the Windows icon, and the stats page's home-screen icons."""
    brand = APP / "brand"
    brand.mkdir(exist_ok=True)
    render(icon(small=True), 64).save(brand / "tray-64.png", optimize=True)
    ico(brand / "roundlocker.ico", (16, 20, 24, 32, 40, 48, 64, 128, 256))
    icons = APP / "stats_app" / "icons"
    icon_png(192).save(icons / "icon-192.png", optimize=True)
    icon_png(512).save(icons / "icon-512.png", optimize=True)
    icon_png(180).save(icons / "apple-touch-icon.png", optimize=True)
    render(icon(pad=34), 512).save(icons / "icon-maskable-512.png", optimize=True)


def main():
    files = {}
    for t in THEMES:
        files[f"wordmark-{t}.svg"] = wordmark(t)
        files[f"mark-{t}.svg"] = mark(t)
        files[f"mark-small-{t}.svg"] = mark(t, small=True)
    files["icon.svg"] = icon()
    files["icon-small.svg"] = icon(small=True)
    for name, text in files.items():
        (HERE / name).write_text(text)

    PNG.mkdir(exist_ok=True)
    for size in (1024, 512, 192, 180, 64, 48, 32, 16):
        icon_png(size).save(PNG / f"icon-{size}.png", optimize=True)
    for t in THEMES:
        render(files[f"mark-{t}.svg"], 1024).save(PNG / f"mark-{t}-1024.png", optimize=True)
        render(files[f"wordmark-{t}.svg"], 2400).save(PNG / f"wordmark-{t}-2400.png", optimize=True)
    ico(HERE / "favicon.ico", (16, 32, 48))
    app_files()
    print("wrote", len(files), "SVGs,", len(list(PNG.iterdir())), "PNGs and favicon.ico")


if __name__ == "__main__":
    main()
