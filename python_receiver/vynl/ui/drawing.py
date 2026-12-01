"""Tk canvas drawing helpers."""


def rounded_rect_points(x1, y1, x2, y2, radius):
    """Return a smooth Tk canvas polygon for a rounded rectangle."""
    radius = min(radius, max(0, (x2 - x1) / 2), max(0, (y2 - y1) / 2))
    return (x1 + radius, y1, x2 - radius, y1, x2, y1, x2, y1 + radius,
            x2, y2 - radius, x2, y2, x2 - radius, y2, x1 + radius, y2,
            x1, y2, x1, y2 - radius, x1, y1 + radius, x1, y1)
