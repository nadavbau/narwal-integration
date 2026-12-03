"""Zones fitted to the floor and kept off the dock."""
import zlib

from custom_components.narwal.narwal_client.models import MapSnapshot, Pose
from custom_components.narwal.narwal_client.zones import cells_of, fit_zone, image_to_grid, rect_to_image


def _varint(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return bytes(out)


def _snap(station=None, walls=False):
    # 30 x 20 cells, border at (-10, -5); floor (room 1) only in columns 5..24, rows 3..16.
    # walls: the outer ring of that room is wall (type & 0x10).
    w, h = 30, 20

    def cell(r, c):
        if not (5 <= c <= 24 and 3 <= r <= 16):
            return 0
        return (1 << 8) | (0x10 if walls and (c in (5, 24) or r in (3, 16)) else 0)

    cells = [cell(r, c) for r in range(h) for c in range(w)]
    body = b"".join(_varint(v) for v in cells)
    grid = zlib.compress(b"\x0a" + _varint(len(body)) + body)
    return MapSnapshot(map_id=1, width=w, height=h, resolution_mm=60, left=-10, bottom=-5,
                       grid=grid, station=station)


def test_shrinks_to_floor():
    snap = _snap()
    # Floor in map coords: x -5..14, y -2..11.
    assert fit_zone(snap, (-10, -5, 0, 0)) == (-5, -2, 0, 0)
    assert fit_zone(snap, (-10, -5, -7, -4)) is None


def test_walls_are_not_floor():
    assert fit_zone(_snap(walls=True), (-10, -5, 19, 14)) == (-4, -1, 13, 10)


def test_dock_left_out():
    snap = _snap(Pose(x=0, y=11))
    # Dock box: x -8..8, y 3..19. Cutting below it keeps the largest rectangle.
    assert fit_zone(snap, (-5, -2, 14, 11)) == (-5, -2, 14, 2)


def test_image_round_trip():
    snap = _snap()
    fx = rect_to_image(snap, (-5, -2, 0, 0))
    a = image_to_grid(snap, fx[0], fx[1])
    b = image_to_grid(snap, fx[2], fx[3])
    assert cells_of(*a, *b) == (-5, -2, 0, 0)
