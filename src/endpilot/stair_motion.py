"""Observed support and clearance for walking over partial-height surfaces."""

from enum import Enum
from functools import cache
from itertools import product
from math import ceil, floor

from .simulation import (
    _CONTACT_EPSILON as _TREAD_CONTACT_EPSILON, _EPSILON, _PLAYER_HEIGHT as _HEIGHT,
    _PLAYER_HALF_WIDTH as _HALF_WIDTH, _SHAPE_BOTTOM, _SHAPE_TOP, _SNOW_STEP_LIMIT, _world_boxes,
    PlayerSimulationState, _OrdinaryEdge, _ordinary_launch_pose, _ordinary_step_edge,
)

_MAX_RISE = .5625
_DOOR_PANEL_THICKNESS = 3 / 16
_GRASS_PATH_DROP = 1 / 16
_LEVEL_TOLERANCE = .005


def tread_kind(blocks, cell):
    x, y, z = cell
    for position in (cell, (x, y - 1, z)):
        block = blocks.observed_block(position)
        state = None if block is None or block.is_air else blocks._vanilla_state(block.runtime_id)
        if state is not None and state.name.endswith("_stairs"):
            return "stair"
        if state is not None and state.name.endswith("_slab") and not state.unit_cube:
            return "slab"
        if state is not None and state.name == "minecraft:snow_layer" and state.collision_boxes:
            top = position[1] + max(box[4] for box in state.collision_boxes)
            if round(top) == y:
                return "snow"
    return None


def _tread_shapes(blocks):
    @cache
    def shapes(cell):
        block = blocks.observed_block(cell)
        state = None if block is None or block.is_air else blocks._vanilla_state(block.runtime_id)
        overlay = blocks.air(cell, layer=1)
        if overlay is False or (state is not None and (state.unsafe_support or state.name.endswith("_door"))):
            return False
        if block is None:
            return None
        boxes = () if block.is_air is True else blocks._collision_boxes(block, state, dry=overlay is True)
        if boxes is None:
            return None
        if boxes and state is not None and state.name == "minecraft:snow_layer":
            support = blocks._snow_layer_support(cell)
            if support is not True:
                return support
        world = _world_boxes(cell, boxes)
        return (*world, None) if overlay is None else world

    return shapes


def _footprint(coordinate):
    return range(floor(coordinate - _HALF_WIDTH + _TREAD_CONTACT_EPSILON),
                 floor(coordinate + _HALF_WIDTH - _TREAD_CONTACT_EPSILON) + 1)


def _tread_level(shapes, x, z, low, high, *, previous=None, clearance=None):
    columns = tuple(product(_footprint(x), _footprint(z)))

    def overlapping(cell_shapes, bottom, top):
        for bx, bz in columns:
            for by in range(bottom, top):
                boxes = cell_shapes((bx, by, bz))
                if boxes is None or boxes is False:
                    yield boxes
                    continue
                yield from (box for box in boxes
                            if box is None or (box[0] < x + _HALF_WIDTH - _TREAD_CONTACT_EPSILON
                            and box[3] > x - _HALF_WIDTH + _TREAD_CONTACT_EPSILON
                            and box[2] < z + _HALF_WIDTH - _TREAD_CONTACT_EPSILON
                            and box[5] > z - _HALF_WIDTH + _TREAD_CONTACT_EPSILON))

    support = tuple(overlapping(shapes, floor(low - _EPSILON), ceil(high)))
    if False in support:
        return False
    if None in support:
        return None
    level = max((box[4] for box in support if low - _EPSILON <= box[4] <= high + _EPSILON), default=None)
    if level is None:
        return False
    # The collision export reaches half a block above and 1/16 below its cell.
    head = max(level, previous) + _HEIGHT if previous is not None else level + _HEIGHT
    body = tuple(overlapping(shapes if clearance is None else clearance,
                             floor(level - (_SHAPE_TOP - 1) + _EPSILON), ceil(head - _SHAPE_BOTTOM)))
    if False in body or any(box is not None and box[1] < head - _EPSILON and box[4] > level + _EPSILON
                            for box in body):
        return False
    return None if None in body else level


def _tread_samples(shapes, start, destination, low, high, *, contact_epsilon=0.):
    x, z = start
    end_x, end_z = destination
    dx, dz = end_x - x, end_z - z
    heights = range(floor(low - _SHAPE_TOP), ceil(high + _SHAPE_TOP + _HEIGHT - _SHAPE_BOTTOM))
    samples = {0., 1.}
    for bx, bz in product(
        range(floor(min(x, end_x) - _HALF_WIDTH), floor(max(x, end_x) + _HALF_WIDTH) + 1),
        range(floor(min(z, end_z) - _HALF_WIDTH), floor(max(z, end_z) + _HALF_WIDTH) + 1),
    ):
        faces = ({bx, bx + 1}, {bz, bz + 1})
        for by in heights:
            for box in shapes((bx, by, bz)) or ():
                if box is None:
                    continue
                faces[0].update((box[0], box[3]))
                faces[1].update((box[2], box[5]))
        for start, delta, bounds in zip((x, z), (dx, dz), faces, strict=True):
            if delta:
                for face in bounds:
                    for offset in (-_HALF_WIDTH + contact_epsilon, _HALF_WIDTH - contact_epsilon):
                        fraction = (face + offset - start) / delta
                        if 0 < fraction < 1:
                            samples.add(fraction)
    events = sorted(samples)
    samples.update((a + b) / 2 for a, b in zip(events, events[1:]))
    return ((x + t * dx, z + t * dz) for t in sorted(samples))


def tread_fall_floors(blocks, origin, destination, *, falling_to):
    """Find the floor height range below both axis orders of an airborne step."""
    x, height, z = origin
    end_x, end_z = destination
    low = falling_to - _MAX_RISE
    shapes = _tread_shapes(blocks)
    lowest, highest = height, low
    for corner in ((end_x, z), (x, end_z)):
        for a, b in (((x, z), corner), (corner, destination)):
            for px, pz in _tread_samples(shapes, a, b, low, height):
                level = _tread_level(shapes, px, pz, low, height, previous=height)
                if level is None or level is False:
                    return level
                lowest, highest = min(lowest, level), max(highest, level)
    return lowest, highest


def _tread_sweep(shapes, origin, destination, *, end_height=None, axis_orders=False, clearance=None):
    x, height, z = origin
    end_height = height if end_height is None else end_height
    points = _tread_samples(shapes if clearance is None else clearance, (x, z), destination,
                            min(height, end_height), max(height, end_height),
                            contact_epsilon=0. if clearance is None else _TREAD_CONTACT_EPSILON)
    for index, (px, pz) in enumerate(points):
        step = _MAX_RISE if index else 0.
        height = _tread_level(shapes, px, pz, height - step, height + step, previous=height, clearance=clearance)
        if height is None or height is False:
            return height
    end_x, end_z = destination
    if axis_orders and x != end_x and z != end_z:
        for mx, mz in ((end_x, z), (x, end_z)):
            middle = _tread_sweep(shapes, origin, (mx, mz), end_height=end_height, clearance=clearance)
            if middle is None or middle is False:
                return middle
            level = _tread_sweep(shapes, (mx, middle, mz), destination, end_height=end_height, clearance=clearance)
            if level is None or level is False:
                return level
            if level != height:
                return False
    return height


def _traversal_shapes(blocks):
    @cache
    def geometry(cell):
        shapes = blocks.terrain.static_traversal_shapes(cell)
        if shapes is None or shapes is False:
            return shapes, shapes
        return tuple(_world_boxes(cell, boxes) for boxes in shapes)

    return lambda cell: geometry(cell)[0], lambda cell: geometry(cell)[1]


class Surface(Enum):
    """One support and headroom solver for planning, feedback and coasting."""

    TREAD = "tread"
    TRAVERSAL = "traversal"

    def _geometry(self, blocks):
        # Never retain cached shapes across an await or a new observation scope.
        if self is Surface.TRAVERSAL:
            return _traversal_shapes(blocks)
        return _tread_shapes(blocks), None

    def stance(self, blocks, cell):
        x, y, z = cell
        support, body = self._geometry(blocks)
        height = _tread_level(support, x + .5, z + .5, y - .5, y + .5, clearance=body)
        return height if height is None or height is False or round(height) == y else False

    @staticmethod
    def _contact(support, body, feet):
        x, y, z = feet
        return _tread_level(support, x, z, y - _LEVEL_TOLERANCE, y + _LEVEL_TOLERANCE, clearance=body)

    def footing(self, blocks, feet):
        return self._contact(*self._geometry(blocks), feet)

    def sweep(self, blocks, origin, destination, *, end_height=None, axis_orders=False):
        support, body = self._geometry(blocks)
        if self is Surface.TRAVERSAL:
            # Resolve wire rounding before sweeping the actual static contact.
            start = self._contact(support, body, origin)
            if start is None or start is False:
                return start
            origin = origin[0], start, origin[2]
        result = _tread_sweep(support, origin, destination, end_height=end_height,
                              axis_orders=axis_orders, clearance=body)
        if (self is Surface.TRAVERSAL and end_height is not None and result is not None
                and result is not False and abs(result - end_height) > _LEVEL_TOLERANCE):
            return False
        return result


def tread_direct(blocks, origin, cell, *, axis_orders=False):
    """Verify that a swept path can finish at the center of this feet cell."""
    target = Surface.TREAD.stance(blocks, cell)
    if target is None or target is False:
        return target
    x, _, z = cell
    level = Surface.TREAD.sweep(blocks, origin, (x + .5, z + .5), end_height=target, axis_orders=axis_orders)
    return None if level is None else level is not False and level == target


def tread_edge(graph, source, destination, *, tread_origin, allow_ordinary):
    """Prefer walking from the actual pose or the center before simulating a snow jump."""
    blocks = graph.blocks
    direct = False if tread_origin is None else tread_direct(blocks, tread_origin, destination)
    if direct is True:
        return True
    entry = True if tread_origin is None else tread_direct(blocks, tread_origin, source)
    if entry is not True:
        return None if direct is None or entry is None else False
    first = Surface.TREAD.stance(blocks, source)
    if first is None or first is False:
        return first
    x, _, z = source
    centered = tread_direct(blocks, (x + .5, first, z + .5), destination)
    if centered is False and allow_ordinary and direct is not None:
        levels = snow_step_levels(graph, source, destination)
        if isinstance(levels, tuple):
            motion = snow_step(graph, source, destination, levels, origin=tread_origin)
            return True if isinstance(motion, _OrdinaryEdge) else motion
        return levels
    return None if direct is None and centered is False else centered


def snow_step_levels(graph, source, landing):
    """Two supported snow surfaces whose actual rise exceeds the walking step."""
    if (abs(source[1] - landing[1]) != 1 or not graph.allow_short_descent or graph.ascent_jump_boost != 0
            or graph.rules._ordinary_steps_only or graph.blocks._protocol not in (2225, 2259)):
        return False
    blocks = graph.blocks
    levels = []
    for cell in (source, landing):
        x, y, z = cell
        if blocks.observed_block_name(cell) != "minecraft:snow_layer":
            return False
        backing = blocks._dry_full_support((x, y - 1, z), ordinary_friction=True)
        if backing is not True:
            return backing
        level = Surface.TREAD.stance(blocks, cell)
        if level is None or level is False:
            return level
        levels.append(level)
    if not _MAX_RISE < abs(levels[0] - levels[1]) <= _SNOW_STEP_LIMIT:
        return False
    return tuple(levels)


def snow_step(graph, source, landing, levels, *, origin=None):
    """Prove the return from rest and the outward motion from the actual stance."""
    def motion(a, b, first, last, feet):
        if feet is None:
            feet = (a[0] + .5, first, a[2] + .5)
        launch = _ordinary_launch_pose(graph.blocks, a, (feet, (0., 0.)))
        if not isinstance(launch, PlayerSimulationState):
            return launch
        kind = "jump" if last > first else "drop"
        return _ordinary_step_edge(graph.blocks, b, kind, launch, snow_height=last, immediate_jump=True)

    first, last = levels
    reverse = motion(landing, source, last, first, None)
    if not isinstance(reverse, _OrdinaryEdge):
        return reverse
    return motion(source, landing, first, last, origin)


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
        return _world_boxes(cell, primary)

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
    path = blocks.terrain.dry_grass_path_stance(source) if allow_path_door and rise == 1 else False
    if path is not False:
        panel = blocks._open_door_panel(bank)
        if isinstance(panel, tuple):
            doorway = source, bank, panel
        stances = path, panel, blocks._door_walk_support(bank)
        start_height -= _GRASS_PATH_DROP
    else:
        stances = blocks.terrain.flat_stance(source), blocks.terrain.flat_stance(bank)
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
