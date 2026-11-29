"""Observed collision for a bounded straight stair ascent."""

from functools import cache
from itertools import product
from math import ceil, floor

_HALF_WIDTH = .30
_HEIGHT = 1.8
_MAX_RISE = .5625
_EPSILON = 1e-8


def is_stair_ascent(source, bank):
    x, y, z = (b - a for a, b in zip(source, bank, strict=True))
    return y in (1, 2) and (abs(x), abs(z)) in ((y + 1, 0), (0, y + 1))


def stair_height(blocks, origin, destination, axis, *, rise=1):
    """Resolve support along a same-axis sweep; None means missing evidence."""
    x, height, z = origin
    end_x, end_z = destination
    fixed = z if axis == 0 else x
    start, end = (x, end_x) if axis == 0 else (z, end_z)
    if abs((end_z if axis == 0 else end_x) - fixed) > _EPSILON:
        return False

    @cache
    def shapes(cell):
        primary = blocks.observed_block_collision_boxes(cell)
        overlay = blocks.observed_block(cell, layer=1)
        if primary is None or overlay is None or overlay.is_air is None:
            return None
        if not overlay.is_air:
            return False
        return tuple(tuple(v + cell[i % 3] for i, v in enumerate(box)) for box in primary)

    low, high = sorted((start, end))
    lateral = range(floor(fixed - _HALF_WIDTH), floor(fixed + _HALF_WIDTH) + 1)
    columns = range(floor(low - _HALF_WIDTH), floor(high + _HALF_WIDTH) + 1)
    points = {low, high}
    for along, side, y in product(columns, lateral, range(floor(height - _EPSILON), ceil(height + rise + _HEIGHT))):
        cell = (along, y, side) if axis == 0 else (side, y, along)
        boxes = shapes(cell)
        faces = {along, along + 1}
        if boxes:
            for box in boxes:
                faces.update((box[axis], box[axis + 3]))
        points.update(a for f in faces for a in (f - _HALF_WIDTH, f + _HALF_WIDTH) if low < a < high)
    events = sorted(points)
    samples = sorted(points | {(a + b) / 2 for a, b in zip(events, events[1:])}, reverse=end < start)
    for along in samples:
        cx, cz = (along, fixed) if axis == 0 else (fixed, along)
        boxes = []
        for bx, by, bz in product(range(floor(cx - _HALF_WIDTH + _EPSILON), floor(cx + _HALF_WIDTH - _EPSILON) + 1),
                                  range(floor(height - _EPSILON), ceil(height + _HEIGHT + _MAX_RISE)),
                                  range(floor(cz - _HALF_WIDTH + _EPSILON), floor(cz + _HALF_WIDTH - _EPSILON) + 1)):
            observed = shapes((bx, by, bz))
            if observed is None or observed is False:
                return observed
            boxes.extend(b for b in observed
                         if b[0] < cx + _HALF_WIDTH - _EPSILON and b[3] > cx - _HALF_WIDTH + _EPSILON
                         and b[2] < cz + _HALF_WIDTH - _EPSILON and b[5] > cz - _HALF_WIDTH + _EPSILON)
        top = max((b[4] for b in boxes if height - _EPSILON <= b[4] <= height + _MAX_RISE), default=None)
        if top is None or any(b[1] < top + _HEIGHT - _EPSILON and b[4] > top + _EPSILON for b in boxes):
            return False
        height = top
    return height


def stair_edge(blocks, source, bank):
    sx, sy, sz = source
    bx, by, bz = bank
    rise = by - sy
    dx, dz = (bx - sx) // (rise + 1), (bz - sz) // (rise + 1)
    stances = blocks._flat_stance(source), blocks._flat_stance(bank)
    if False in stances:
        return False
    unknown = None in stances
    for i in range(1, rise + 1):
        observed = blocks.observed_block((sx + i * dx, sy + i - 1, sz + i * dz))
        if observed is None:
            unknown = True
            continue
        state = blocks._vanilla_state(observed.runtime_id)
        if state is None or not state.name.endswith("_stairs") or state.unsafe_support:
            return False
    if unknown:
        return None
    level = stair_height(blocks, (sx+.5,sy,sz+.5), (bx+.5,bz+.5), 0 if bx != sx else 2, rise=rise)
    return level if level is None or level is False else level == by
