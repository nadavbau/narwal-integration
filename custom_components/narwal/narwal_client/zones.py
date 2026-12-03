"""Fit a drawn zone to the floor.

The robot refuses a zone with the dock inside ("cannot reach that area"), and a
user should be free to draw past the walls. So a drawn rectangle is shrunk to
the floor it covers and, if the dock is inside, cut on the side that keeps the
largest rectangle. Rectangles are (left, bottom, right, top) in grid cells,
inclusive, in the frame robot poses use.
"""

from __future__ import annotations

import math
from functools import lru_cache

from .map_renderer import MARGIN_CELLS, decode_grid

# Cells kept free around the dock's pose (60 mm cells: about 0.5 m each way).
DOCK_MARGIN_CELLS = 8

Rect = tuple[int, int, int, int]


def floor_mask(snapshot) -> list[list[bool]] | None:
    """mask[row][col], row 0 = bottom row: True on floor (room or unassigned floor)."""
    w, h = snapshot.width, snapshot.height
    if not snapshot.grid or w <= 0 or h <= 0:
        return None
    return _floor_mask(snapshot.grid, w, h)


@lru_cache(maxsize=1)
def _floor_mask(grid: bytes, w: int, h: int) -> list[list[bool]] | None:
    # Cached: decoding the grid is slow and runs in the event loop, once per
    # zone and per preview. One entry is enough, a robot has one live map.
    cells = decode_grid(grid)
    if cells is None:
        return None
    cells += [0] * (w * h - len(cells))

    def is_floor(v: int) -> bool:
        # 0 unknown, 0x28 obstacle, 0x20 unassigned floor; room cells carry an
        # id, and type & 0x10 marks their walls.
        return v == 0x20 or ((v >> 8) >= 1 and not v & 0x10)

    return [[is_floor(cells[r * w + c]) for c in range(w)] for r in range(h)]


def image_to_grid(snapshot, fx: float, fy: float) -> tuple[float, float]:
    """Point on the rendered map image -> map coordinates (grid cells).

    ``fx``/``fy`` are fractions (0-1) of the image width/height from the
    top-left corner, so they don't depend on the render scale. Undoes what
    render_map does: vertical flip, clockwise rotation, margin. The result is
    in the same absolute frame as robot poses (border offset added back).
    """
    w, h = snapshot.width, snapshot.height
    rotate = (-snapshot.rotate_angle) % 360
    rw, rh = (h, w) if rotate in (90, 270) else (w, h)
    x = fx * (rw + 2 * MARGIN_CELLS) - MARGIN_CELLS
    y = fy * (rh + 2 * MARGIN_CELLS) - MARGIN_CELLS
    if rotate == 90:
        x, y = w - y, x
    elif rotate == 180:
        x, y = w - x, h - y
    elif rotate == 270:
        x, y = y, h - x
    # Unflipped grid: y grows upwards from the bottom row. A pose of n sits at
    # the centre of cell n (render_map draws it at n + 0.5), hence the - 0.5.
    gx = min(max(x, 0.0), w) - 0.5
    gy = min(max(h - y, 0.0), h) - 0.5
    return gx + snapshot.left, gy + snapshot.bottom


def grid_to_image(snapshot, gx: float, gy: float) -> tuple[float, float]:
    """Inverse of image_to_grid: map coordinates -> image fractions."""
    w, h = snapshot.width, snapshot.height
    rotate = (-snapshot.rotate_angle) % 360
    rw, rh = (h, w) if rotate in (90, 270) else (w, h)
    x = gx + 0.5 - snapshot.left
    y = h - (gy + 0.5 - snapshot.bottom)
    if rotate == 90:
        x, y = y, w - x
    elif rotate == 180:
        x, y = w - x, h - y
    elif rotate == 270:
        x, y = h - y, x
    return (x + MARGIN_CELLS) / (rw + 2 * MARGIN_CELLS), (y + MARGIN_CELLS) / (rh + 2 * MARGIN_CELLS)


def rect_to_image(snapshot, rect: Rect) -> list[float]:
    """Inclusive cell rectangle -> [x1, y1, x2, y2] image fractions (outer cell edges)."""
    left, bottom, right, top = rect
    ax, ay = grid_to_image(snapshot, left - 0.5, bottom - 0.5)
    bx, by = grid_to_image(snapshot, right + 0.5, top + 0.5)
    return [min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)]


def cells_of(x1: float, y1: float, x2: float, y2: float) -> Rect:
    """Drawn rectangle in grid coordinates -> inclusive cell rectangle (at least one cell)."""
    left, bottom = math.ceil(min(x1, x2)), math.ceil(min(y1, y2))
    right = max(left, math.floor(max(x1, x2)))
    top = max(bottom, math.floor(max(y1, y2)))
    return left, bottom, right, top


def _shrink_to_floor(snapshot, mask, rect: Rect) -> Rect | None:
    left, bottom, right, top = rect
    cols, rows = [], []
    for gy in range(bottom, top + 1):
        r = gy - snapshot.bottom
        if not 0 <= r < snapshot.height:
            continue
        for gx in range(left, right + 1):
            c = gx - snapshot.left
            if 0 <= c < snapshot.width and mask[r][c]:
                cols.append(gx)
                rows.append(gy)
    if not cols:
        return None
    return min(cols), min(rows), max(cols), max(rows)


def fit_zone(snapshot, rect: Rect) -> Rect | None:
    """Shrink ``rect`` to the floor and keep the dock out. None if nothing is left."""
    mask = floor_mask(snapshot)
    if mask is None:
        return rect
    fitted = _shrink_to_floor(snapshot, mask, rect)
    station = snapshot.station
    if fitted is None or station is None:
        return fitted
    sx, sy = round(station.x), round(station.y)
    m = DOCK_MARGIN_CELLS
    dl, db, dr, dt = sx - m, sy - m, sx + m, sy + m
    left, bottom, right, top = fitted
    if right < dl or left > dr or top < db or bottom > dt:
        return fitted
    # Cut on each side in turn; keep the cut that leaves the largest rectangle.
    options = [
        (left, bottom, dl - 1, top), (dr + 1, bottom, right, top),
        (left, bottom, right, db - 1), (left, dt + 1, right, top),
    ]
    best, best_area = None, 0
    for cand in options:
        cl, cb, cr, ct = cand
        if cr < cl or ct < cb:
            continue
        shrunk = _shrink_to_floor(snapshot, mask, cand)
        if shrunk is None:
            continue
        area = (shrunk[2] - shrunk[0] + 1) * (shrunk[3] - shrunk[1] + 1)
        if area > best_area:
            best, best_area = shrunk, area
    return best


def fit_image_zone(snapshot, x1: float, y1: float, x2: float, y2: float) -> Rect | None:
    """Zone drawn on the map image (corners as fractions) -> the cells to clean."""
    return fit_zone(snapshot, cells_of(*image_to_grid(snapshot, x1, y1), *image_to_grid(snapshot, x2, y2)))
