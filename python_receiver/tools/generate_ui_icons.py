#!/usr/bin/env python3
"""Generate VYNL's original, resolution-independent UI and app-icon artwork.

* UI glyphs (menu + transport) come from the single vector definition in
  ``vynl/ui/icons.py`` and are written as 512 px reference PNGs to
  ``assets/icons/``; the app renders them at runtime from the same geometry.
* The record/tonearm brand layers and the 1024 px app-icon master
  (``assets/vynl-app-icon.png``) are drawn at 4x and reduced with Lanczos.
* Every platform icon is derived from that master: the macOS iconset/.icns
  and the Windows .ico (16-256 px). Sizes up to 48 px use a simplified,
  pixel-hinted redraw of the same artwork so the record and tonearm stay
  legible in the taskbar, title bar and Explorer lists.

Run from anywhere: ``python python_receiver/tools/generate_ui_icons.py``.
"""

import io
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
ICON_DIR = ROOT / "assets" / "icons"
sys.path.insert(0, str(ROOT))
from vynl.ui.icons import MENU_ICONS, TRANSPORT_ICONS, render_icon  # noqa: E402

ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
ICONSET = {  # macOS iconset file name -> pixel size
    "icon_16x16.png": 16, "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32, "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128, "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256, "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512, "icon_512x512@2x.png": 1024,
}
SMALL_ICON_MAX = 48
SCALE = 4
SIZE = 512
INK = (255, 255, 255, 255)


def sc(value):
    if isinstance(value, (tuple, list)):
        return tuple(round(part * SCALE) for part in value)
    return round(value * SCALE)


def canvas(size=SIZE):
    return Image.new("RGBA", (size * SCALE, size * SCALE), (0, 0, 0, 0))


def save(image, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    image.resize((image.width // SCALE, image.height // SCALE),
                 Image.Resampling.LANCZOS).save(path, optimize=True)


def rounded_line(draw, points, width, fill=INK):
    points = [sc(point) for point in points]
    width = sc(width)
    draw.line(points, fill=fill, width=width, joint="curve")
    radius = width // 2
    for x, y in (points[0], points[-1]):
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=fill)


def make_ui_glyphs():
    """512 px reference PNGs of the in-app icon family (white on transparent)."""
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    for name in MENU_ICONS + TRANSPORT_ICONS:
        render_icon(name, SIZE).save(ICON_DIR / f"{name}.png", optimize=True)


def make_record_layers():
    disc = canvas(1024); draw = ImageDraw.Draw(disc)
    center = sc(512); outer = sc(366)
    draw.ellipse((center - outer, center - outer, center + outer, center + outer),
                 fill=(16, 17, 21, 255), outline=(244, 244, 247, 255), width=sc(20))
    for radius, shade, width in ((316, 82, 7), (276, 60, 5), (232, 72, 5),
                                 (188, 54, 4)):
        r = sc(radius)
        draw.ellipse((center-r, center-r, center+r, center+r),
                     outline=(shade, shade, shade + 4, 255), width=sc(width))
    draw.ellipse(sc((398, 398, 626, 626)), fill=(245, 245, 248, 255))
    draw.ellipse(sc((480, 480, 544, 544)), fill=(21, 22, 27, 255))
    save(disc, ROOT / "assets" / "vynl-record-disc.png")

    arm = canvas(1024); draw = ImageDraw.Draw(arm)
    draw.ellipse(sc((768, 142, 912, 286)), fill=(238, 239, 243, 255),
                 outline=(31, 32, 38, 255), width=sc(14))
    draw.ellipse(sc((812, 186, 868, 242)), fill=(46, 48, 56, 255))
    rounded_line(draw, [(836, 236), (802, 340), (730, 604)], 30,
                 (238, 239, 243, 255))
    rounded_line(draw, [(730, 604), (682, 680)], 34, (238, 239, 243, 255))
    draw.rounded_rectangle(sc((645, 664, 705, 723)), radius=sc(14),
                           fill=(238, 239, 243, 255))
    save(arm, ROOT / "assets" / "vynl-tonearm.png")

    composite = Image.alpha_composite(disc, arm)
    save(composite, ROOT / "assets" / "vynl-record-icon.png")

    app = canvas(1024); app_draw = ImageDraw.Draw(app)
    app_draw.rounded_rectangle(sc((44, 44, 980, 980)), radius=sc(222),
                               fill=(23, 24, 29, 255))
    glow = Image.new("RGBA", app.size, (0, 0, 0, 0)); gd = ImageDraw.Draw(glow)
    gd.ellipse(sc((150, 160, 860, 870)), fill=(96, 81, 122, 65))
    from PIL import ImageFilter
    glow = glow.filter(ImageFilter.GaussianBlur(sc(70)))
    app.alpha_composite(glow)
    compact = composite.resize(sc((850, 850)), Image.Resampling.LANCZOS)
    app.alpha_composite(compact, sc((87, 87)))
    save(app, ROOT / "assets" / "vynl-app-icon.png")


TILE = (23, 24, 29, 255)
INK_LIGHT = (245, 245, 248, 255)


def render_small_app_icon(size):
    """Simplified, pixel-hinted redraw of the master for 16-48 px.

    Same tile, record and tonearm as the master, but grooves are reduced,
    the glow is dropped and every stroke keeps at least ~1.2 output pixels
    so the mark does not dissolve into grey when Windows shows it small.
    """
    ss = 16
    big = size * ss
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    def px(value):
        return value * ss

    margin = max(0.0, size * .043)
    draw.rounded_rectangle((px(margin), px(margin), px(size - margin), px(size - margin)),
                           radius=px(size * .217), fill=TILE)
    # The record grows a little at small sizes; the arm keeps its position.
    cx = cy = size * .5
    radius = size * (.335 if size <= 24 else .315)
    ring = max(1.15, size * .022)
    draw.ellipse((px(cx - radius), px(cy - radius), px(cx + radius), px(cy + radius)),
                 fill=(16, 17, 21, 255), outline=INK_LIGHT, width=round(px(ring)))
    grooves = () if size < 32 else ((.74,) if size < 48 else (.80, .64))
    for factor in grooves:
        r = radius * factor
        draw.ellipse((px(cx - r), px(cy - r), px(cx + r), px(cy + r)),
                     outline=(92, 93, 100, 255), width=round(px(max(.8, size * .012))))
    label = radius * (.36 if size <= 24 else .31)
    draw.ellipse((px(cx - label), px(cy - label), px(cx + label), px(cy + label)),
                 fill=INK_LIGHT)
    hole = max(.55, label * .3)
    draw.ellipse((px(cx - hole), px(cy - hole), px(cx + hole), px(cy + hole)), fill=TILE)

    arm_width = max(1.25, size * .026)
    pivot = (size * .768, size * .258)
    elbow = (size * .728, size * .42)
    head = (size * .675, size * .655)
    points = [(px(x), px(y)) for x, y in (pivot, elbow, head)]
    draw.line(points, fill=INK_LIGHT, width=round(px(arm_width)), joint="curve")
    pivot_r = max(1.35, size * .062)
    draw.ellipse((px(pivot[0] - pivot_r), px(pivot[1] - pivot_r),
                  px(pivot[0] + pivot_r), px(pivot[1] + pivot_r)), fill=INK_LIGHT)
    if size >= 32:
        inner = pivot_r * .45
        draw.ellipse((px(pivot[0] - inner), px(pivot[1] - inner),
                      px(pivot[0] + inner), px(pivot[1] + inner)), fill=(46, 48, 56, 255))
    shell = max(1.1, size * .034)
    draw.rounded_rectangle((px(head[0] - shell), px(head[1] - shell * .6),
                            px(head[0] + shell * .9), px(head[1] + shell * 1.3)),
                           radius=px(shell * .45), fill=INK_LIGHT)
    small = image.resize((size, size), Image.Resampling.LANCZOS)
    # A light unsharp pass on colour only restores edge contrast lost to the
    # Lanczos reduction without haloing the transparent corners.
    alpha = small.getchannel("A")
    rgb = small.convert("RGB").filter(ImageFilter.UnsharpMask(radius=.6, percent=70,
                                                              threshold=0))
    small = rgb.convert("RGBA")
    small.putalpha(alpha)
    return small


def render_app_icon(size, master=None):
    """One app-icon size: the master for >= 64 px, the hinted redraw below."""
    if size <= SMALL_ICON_MAX:
        return render_small_app_icon(size)
    master = master or Image.open(ROOT / "assets" / "vynl-app-icon.png").convert("RGBA")
    return master.resize((size, size), Image.Resampling.LANCZOS)


def write_ico(path, images):
    """Write a multi-resolution .ico with one PNG-compressed entry per size.

    Pillow's ICO writer resizes a single image; writing the directory here
    keeps the separately hinted small sizes.
    """
    blobs = []
    for image in images:
        buffer = io.BytesIO()
        image.save(buffer, "PNG", optimize=True)
        blobs.append((image.width, image.height, buffer.getvalue()))
    header = struct.pack("<HHH", 0, 1, len(blobs))
    offset = 6 + 16 * len(blobs)
    entries, data = b"", b""
    for width, height, blob in blobs:
        entries += struct.pack("<BBBBHHII", width % 256, height % 256, 0, 0, 1, 32,
                               len(blob), offset + len(data))
        data += blob
    path.write_bytes(header + entries + data)


def make_platform_icons():
    master = Image.open(ROOT / "assets" / "vynl-app-icon.png").convert("RGBA")
    images = [render_app_icon(size, master) for size in ICO_SIZES]
    for target in (REPO / "windows_app" / "VYNL.ico", ROOT / "assets" / "VYNL.ico"):
        write_ico(target, images)

    iconset = REPO / "macos_app" / "VYNL2.iconset"
    iconset.mkdir(parents=True, exist_ok=True)
    for name, size in ICONSET.items():
        render_app_icon(size, master).save(iconset / name, optimize=True)
    icns = REPO / "macos_app" / "VYNL.icns"
    if shutil.which("iconutil"):
        # iconutil requires the directory to end in .iconset; work on a copy.
        with tempfile.TemporaryDirectory() as temp:
            staged = Path(temp) / "VYNL.iconset"
            shutil.copytree(iconset, staged)
            subprocess.run(["iconutil", "-c", "icns", str(staged), "-o", str(icns)],
                           check=True)
    else:
        master.save(icns, sizes=[(16, 16), (32, 32), (64, 64), (128, 128),
                                 (256, 256), (512, 512), (1024, 1024)])


def main():
    for maker in (make_ui_glyphs, make_record_layers, make_platform_icons):
        maker()


if __name__ == "__main__":
    main()
