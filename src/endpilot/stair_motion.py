"""Observed collision for a bounded straight stair ascent."""

from functools import cache
from itertools import product
from math import ceil, floor

_HALF_WIDTH = .30
_HEIGHT = 1.8
_MAX_RISE = .5625
_EPSILON = 1e-8
_DOOR_PANEL_THICKNESS = 3 / 16
_GRASS_PATH_DROP = 1 / 16


def is_stair_ascent(source, bank):
    x, y, z = (b - a for a, b in zip(source, bank, strict=True))
    return y in (1, 2) and (abs(x), abs(z)) in ((y + 1, 0), (0, y + 1))


def stair_height(blocks, origin, destination, axis, *, rise=1, doorway=None):
    """Resolve support along a same-axis sweep; None means missing evidence."""
    x, height, z = origin
    end_x, end_z = destination
    fixed = z if axis == 0 else x
    start, end = (x, end_x) if axis == 0 else (z, end_z)
    if abs((end_z if axis == 0 else end_x) - fixed) > _EPSILON:
        return False

    low, high = sorted((start, end))
    if doorway is not None:
        source, bank, (panel_axis, low_side) = doorway
        inset = _HALF_WIDTH + _DOOR_PANEL_THICKNESS
        intrudes = (fixed < bank[panel_axis] + inset if low_side
                    else fixed > bank[panel_axis] + 1 - inset)
        if (panel_axis == axis or fixed - _HALF_WIDTH < bank[panel_axis]
                or fixed + _HALF_WIDTH > bank[panel_axis] + 1 or intrudes
                or low - _HALF_WIDTH < min(source[axis], bank[axis])
                or high + _HALF_WIDTH > max(source[axis], bank[axis]) + 1):
            return False
        upper = (bank[0], bank[1] + 1, bank[2])
        path_floor = (source[0], source[1] - 1, source[2])

    @cache
    def shapes(cell):
        if doorway is not None and cell in (bank, upper):
            # The straight sweep stays on the clear side of both paired halves.
            primary = ()
        elif doorway is not None and cell == path_floor:
            # The dry-path stance identifies its full-width, fifteen-sixteenths support.
            primary = ((0, 0, 0, 1, 1 - _GRASS_PATH_DROP, 1),)
        else:
            primary = blocks.observed_block_collision_boxes(cell)
        overlay = blocks.observed_block(cell, layer=1)
        if primary is None or overlay is None or overlay.is_air is None:
            return None
        if not overlay.is_air:
            return False
        return tuple(tuple(v + cell[i % 3] for i, v in enumerate(box)) for box in primary)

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
        highest = min(height + _MAX_RISE, bank[1]) if doorway is not None else height + _MAX_RISE
        boxes = []
        for bx, by, bz in product(range(floor(cx - _HALF_WIDTH + _EPSILON), floor(cx + _HALF_WIDTH - _EPSILON) + 1),
                                  range(floor(height - _EPSILON), ceil(highest + _HEIGHT)),
                                  range(floor(cz - _HALF_WIDTH + _EPSILON), floor(cz + _HALF_WIDTH - _EPSILON) + 1)):
            observed = shapes((bx, by, bz))
            if observed is None or observed is False:
                return observed
            boxes.extend(b for b in observed
                         if b[0] < cx + _HALF_WIDTH - _EPSILON and b[3] > cx - _HALF_WIDTH + _EPSILON
                         and b[2] < cz + _HALF_WIDTH - _EPSILON and b[5] > cz - _HALF_WIDTH + _EPSILON)
        top = max((b[4] for b in boxes if height - _EPSILON <= b[4] <= highest), default=None)
        if top is None or any(b[1] < top + _HEIGHT - _EPSILON and b[4] > top + _EPSILON for b in boxes):
            return False
        height = top
    return height


def stair_edge(blocks, source, bank, *, allow_path_door=False):
    sx, sy, sz = source
    bx, by, bz = bank
    rise = by - sy
    dx, dz = (bx - sx) // (rise + 1), (bz - sz) // (rise + 1)
    doorway = None
    start_height = sy
    axis = 0 if dx else 2
    path = blocks._dry_grass_path_stance(source) if allow_path_door and rise == 1 else False
    if path is not False:
        panel = blocks._open_door_panel(bank)
        if isinstance(panel, tuple):
            doorway = source, bank, panel
        stances = path, panel, blocks._door_walk_support(bank)
        start_height -= _GRASS_PATH_DROP
    else:
        stances = blocks._flat_stance(source), blocks._flat_stance(bank)
    if False in stances:
        return False
    unknown = None in stances
    for i in range(1, rise + 1):
        cell = (sx + i * dx, sy + i - 1, sz + i * dz)
        observed = blocks.observed_block(cell)
        if observed is None:
            unknown = True
            continue
        state = blocks._vanilla_state(observed.runtime_id)
        if state is None or not state.name.endswith("_stairs") or state.unsafe_support:
            return False
        if path is not False:
            stair = blocks.observed_block_state(cell)
            if stair is None:
                unknown = True
            elif stair.properties["upside_down_bit"] or stair.properties["minecraft:corner"] != "none":
                return False
    if unknown:
        return None
    level = stair_height(blocks, (sx + .5, start_height, sz + .5), (bx + .5, bz + .5), axis,
                         rise=rise, doorway=doorway)
    return level if level is None or level is False else level == by
