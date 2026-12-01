"""VYNL's original UI icon family, defined once as simple vector geometry.

Every glyph is described on the same 20 x 20 design grid with one 2-unit
stroke and round caps/joins -- the drawing language of the VYNL record mark.
The geometry is rendered two ways from this single source:

* ``render_icon`` rasterises with Pillow at 8x and downsamples with Lanczos,
  for platforms whose Tk canvas does not antialias vector items (Windows,
  Linux) and for the PNG assets written by ``tools/generate_ui_icons.py``.
* ``create_canvas_icon`` / ``place_canvas_icon`` draw the same primitives as
  Tk canvas items. On macOS Tk renders those through Quartz at the display's
  backing scale, so they stay sharp on Retina screens, where a Tk photo image
  would be pixel-doubled.

Tk stores line and polygon vertices as whole canvas units, so every vertex,
circle and arc box below sits on the integer grid (and icons are drawn 1:1 on
it). Curves use Tk ovals/arcs, which Quartz draws analytically; finely
subdivided polylines would visibly stair-step after Tk's rounding.

No third-party icon artwork is used.
"""
import math
import sys

GRID = 20
STROKE = 2
SUPERSAMPLE = 8

# Rendered size in canvas units (points on macOS, pixels elsewhere). Icons
# are drawn 1:1 on the design grid so vertices land on whole units.
NAV_ICON_SIZE = GRID
TRANSPORT_ICON_SIZE = GRID

# Names used by the navigation menu and the transport control.
MENU_ICONS = ("now-playing", "speakers", "identify", "lyrics", "settings")
TRANSPORT_ICONS = ("play", "pause")


def use_vector_icons(platform=None):
    """True where Tk's canvas antialiases at the backing scale (macOS)."""
    return (platform or sys.platform) == "darwin"


# ---- the icon family ----------------------------------------------------------
# Primitives (grid units, y down; arc angles are Tk's: degrees counter-
# clockwise from 3 o'clock):
#   ("line", points, closed)          stroked polyline, round caps and joins
#   ("circle", cx, cy, r)             stroked circle
#   ("arc", cx, cy, r, start, extent) stroked arc with round end caps
#   ("dot", cx, cy, r)                filled circle
#   ("solid", points)                 filled polygon whose corners are
#                                     rounded by a stroke of the same colour
ICONS = {
    # Four level bars: the live signal, centred on the grid.
    "now-playing": (
        ("line", ((4, 8), (4, 12)), False),
        ("line", ((8, 4), (8, 16)), False),
        ("line", ((12, 6), (12, 14)), False),
        ("line", ((16, 9), (16, 11)), False),
    ),
    # Speaker cone with two sound waves.
    "speakers": (
        ("line", ((2, 8), (5, 8), (9, 4), (9, 16), (5, 12), (2, 12)), True),
        ("arc", 10, 10, 3, -50, 100),
        ("arc", 10, 10, 7, -48, 96),
    ),
    # Magnifier: look this record up.
    "identify": (
        ("circle", 9, 9, 6),
        ("line", ((13, 13), (17, 17)), False),
    ),
    # Speech bubble holding a note: words that are sung.
    "lyrics": (
        ("arc", 6, 6, 3, 90, 90),
        ("arc", 14, 6, 3, 0, 90),
        ("arc", 14, 11, 3, 270, 90),
        ("arc", 6, 11, 3, 180, 90),
        ("line", ((6, 3), (14, 3)), False),
        ("line", ((17, 6), (17, 11)), False),
        ("line", ((3, 6), (3, 11)), False),
        ("line", ((14, 14), (10, 14), (6, 17), (6, 14)), False),
        ("dot", 9, 10, 1),
        ("line", ((10, 10), (10, 6), (12, 7)), False),
    ),
    # Three sliders: the adjustments behind Settings.
    "settings": (
        ("line", ((3, 5), (10, 5)), False),
        ("line", ((16, 5), (17, 5)), False),
        ("circle", 13, 5, 2),
        ("line", ((3, 15), (4, 15)), False),
        ("line", ((10, 15), (17, 15)), False),
        ("circle", 7, 15, 2),
        ("line", ((3, 10), (17, 10)), False),
    ),
    # Optically centred: the triangle's bounding box sits 1 unit right of
    # centre so its visual mass (nearer the flat edge) lands on the centre.
    "play": (("solid", ((6, 4), (6, 16), (16, 10))),),
    "pause": (("solid", ((6, 5), (8, 5), (8, 15), (6, 15))),
              ("solid", ((12, 5), (14, 5), (14, 15), (12, 15)))),
}


def icon_shapes(name):
    return ICONS[name]


def _arc_point(cx, cy, r, degrees):
    return (cx + r * math.cos(math.radians(degrees)),
            cy - r * math.sin(math.radians(degrees)))


# ---- raster rendering ----------------------------------------------------------------
def render_icon(name, size, color=(255, 255, 255, 255), stroke=STROKE,
                supersample=SUPERSAMPLE):
    """Return a ``size`` x ``size`` RGBA Pillow image of one icon.

    Drawn at ``supersample``x with round caps and joins, then reduced once
    with Lanczos so diagonals and curves are smooth at 1x.
    """
    from PIL import Image, ImageDraw

    big = size * supersample
    unit = big / GRID
    mask = Image.new("L", (big, big), 0)
    draw = ImageDraw.Draw(mask)
    width = stroke * unit
    half = width / 2

    def dot(x, y, r):
        draw.ellipse((x * unit - r, y * unit - r, x * unit + r, y * unit + r), fill=255)

    def polyline(points, closed):
        points = list(points) + ([points[0]] if closed else [])
        scaled = [(x * unit, y * unit) for x, y in points]
        for start, end in zip(scaled, scaled[1:]):
            draw.line([start, end], fill=255, width=round(width))
        for x, y in points:
            dot(x, y, half)

    for shape in icon_shapes(name):
        kind = shape[0]
        if kind == "line":
            polyline(shape[1], shape[2])
        elif kind == "solid":
            draw.polygon([(x * unit, y * unit) for x, y in shape[1]], fill=255)
            polyline(shape[1], True)
        elif kind == "dot":
            dot(shape[1], shape[2], shape[3] * unit + half)
        elif kind == "circle":
            _, cx, cy, r = shape
            outer, inner = r * unit + half, r * unit - half
            draw.ellipse((cx * unit - outer, cy * unit - outer,
                          cx * unit + outer, cy * unit + outer), fill=255)
            draw.ellipse((cx * unit - inner, cy * unit - inner,
                          cx * unit + inner, cy * unit + inner), fill=0)
        elif kind == "arc":
            _, cx, cy, r, start, extent = shape
            box = ((cx - r) * unit - half, (cy - r) * unit - half,
                   (cx + r) * unit + half, (cy + r) * unit + half)
            # Pillow measures clockwise; Tk (and this table) counter-clockwise.
            draw.arc(box, -(start + extent), -start, fill=255, width=round(width))
            for angle in (start, start + extent):
                dot(*_arc_point(cx, cy, r, angle), half)
    mask = mask.resize((size, size), Image.Resampling.LANCZOS)
    if len(color) > 3 and color[3] != 255:
        mask = mask.point(lambda value: value * color[3] // 255)
    image = Image.new("RGBA", (size, size), tuple(color[:3]) + (0,))
    image.putalpha(mask)
    return image


# ---- Tk canvas (vector) rendering ----------------------------------------------
def _canvas_coords(shape, ox, oy):
    """Canvas coordinates for one primitive with the grid origin at ox, oy."""
    kind = shape[0]
    if kind in ("line", "solid"):
        points = list(shape[1])
        if kind == "line" and shape[2]:
            points.append(points[0])
        return [value for x, y in points for value in (ox + x, oy + y)]
    if kind in ("circle", "dot", "arc"):
        cx, cy, r = shape[1], shape[2], shape[3]
        return [ox + cx - r, oy + cy - r, ox + cx + r, oy + cy + r]
    raise ValueError(kind)


def _cap_coords(shape, ox, oy, angle):
    x, y = _arc_point(shape[1], shape[2], shape[3], angle)
    half = STROKE / 2
    return [ox + x - half, oy + y - half, ox + x + half, oy + y + half]


def _origin(cx, cy):
    # Whole-unit origin: Tk rounds vertices, so keep the grid aligned.
    return round(cx - GRID / 2), round(cy - GRID / 2)


def create_canvas_icon(canvas, name, size, color, tags=(), state="normal"):
    """Create the icon as vector canvas items; returns the item ids.

    ``size`` must equal :data:`GRID`; icons are drawn 1:1 so every vertex
    stays on a whole canvas unit.
    """
    if size != GRID:
        raise ValueError("vector icons are drawn 1:1 on the design grid")
    items = []
    common = {"tags": tags, "state": state}
    for shape in icon_shapes(name):
        kind = shape[0]
        coords = _canvas_coords(shape, 0, 0)
        if kind == "line":
            items.append(canvas.create_line(
                *coords, fill=color, width=STROKE, capstyle="round",
                joinstyle="round", **common))
        elif kind == "solid":
            items.append(canvas.create_polygon(
                *coords, fill=color, outline=color, width=STROKE,
                joinstyle="round", **common))
        elif kind == "circle":
            items.append(canvas.create_oval(
                *coords, outline=color, width=STROKE, **common))
        elif kind == "dot":
            items.append(canvas.create_oval(*coords, fill=color, outline=color,
                                            width=STROKE, **common))
        elif kind == "arc":
            items.append(canvas.create_arc(
                *coords, start=shape[4], extent=shape[5], style="arc",
                outline=color, width=STROKE, **common))
            for angle in (shape[4], shape[4] + shape[5]):
                items.append(canvas.create_oval(
                    *_cap_coords(shape, 0, 0, angle), fill=color, outline="", **common))
    return items


def place_canvas_icon(canvas, items, name, cx, cy, size=GRID):
    """Move vector items created by :func:`create_canvas_icon` to a new centre."""
    ox, oy = _origin(cx, cy)
    index = 0
    for shape in icon_shapes(name):
        canvas.coords(items[index], *_canvas_coords(shape, ox, oy))
        index += 1
        if shape[0] == "arc":
            for angle in (shape[4], shape[4] + shape[5]):
                canvas.coords(items[index], *_cap_coords(shape, ox, oy, angle))
                index += 1
