"""Bounded open portals on one signed, already registered dry level.

An opposed pair remains first. The in-line fallback admits one leaf or two
separate equally aligned leaves sharing a proved continuous corridor.

Geometry source for p2225: CloudburstMC/Data 0021592 (Apache-2.0),
as indexed by LiteLDev/bedboo 1d8d2ae packages/bedrock-data/NOTICE.md.
EndPilot's stock spruce calibration observed two opposed open leaves,
including stale upper open bits. Cloudburst's p2225 state-keyed collision
boxes for the listed stock wooden doors all match spruce.
"""
from dataclasses import dataclass
from itertools import islice

from ._navigation_frontier import _route_owners
from ._navigation_motion import (
    NoDryMotion, _LANE_HALF_WIDTH, _LANE_MARGIN, _OPENING_NEUTRALS,
    _flat_frames, _forward_reentry_spans, _lane, _settled_rise_launch,
)
from ._navigation_plan import NoDryRoute, dry_route_candidates
from ._navigation_terrain import Cell, Rows, TerrainFit, fit_roles, fit_standing, rise_envelope, signed_section, standing_box
from ._navigation_waypoints import (
    LevelWaypoint, LocalShapeHalf, _check_local_pairs, _compile_level_waypoint_phase,
    _separate_halo_cell, compile_level_waypoints, waypoint_owners,
)
from .block_data import _lookup_state_ids, _vanilla_state_properties, vanilla_block_state

# Exact p2225 state hashes joined to CloudburstMC/Data 0021592 blocks.json:
# each listed kind has the same 32 state-keyed panel boxes as spruce.
_WOODEN_DOORS = frozenset({
    "minecraft:acacia_door", "minecraft:bamboo_door", "minecraft:birch_door",
    "minecraft:cherry_door", "minecraft:crimson_door", "minecraft:dark_oak_door",
    "minecraft:jungle_door", "minecraft:mangrove_door", "minecraft:pale_oak_door",
    "minecraft:poplar_door", "minecraft:spruce_door", "minecraft:warped_door", "minecraft:wooden_door",
})
_FACING = "minecraft:cardinal_direction"
_BITS = ("open_bit", "upper_block_bit", "door_hinge_bit")
# Independently bounded search for one stand-alone leaf or one existing opposed pair.
_MAX_TRAVEL = 8
_THICKNESS = 3 / 16
_SEPARATION = 1 / 64  # Added clearance after the existing 0.38 envelope.
_CENTER_BAND = .25
_MARGIN = _LANE_HALF_WIDTH + _LANE_MARGIN
# Open direction from lower facing and hinge0, not a runtime-ID table.
_OPEN_SIDE = {"south": (2, False), "west": (0, True),
              "north": (2, True), "east": (0, False)}


@dataclass(frozen=True, slots=True)
class LevelCorridorRoute:
    waypoints: tuple[LevelWaypoint, ...]
    dependencies: frozenset[Cell]


def _axes(start: Cell, target: Cell) -> tuple[int, int] | None:
    dx, dz = target[0] - start[0], target[2] - start[2]
    if start[1] != target[1]:
        return None
    if 2 <= abs(dx) <= _MAX_TRAVEL and abs(dz) <= 1:
        return 2, 0  # side axis, travel axis
    if 2 <= abs(dz) <= _MAX_TRAVEL and abs(dx) <= 1:
        return 0, 2
    return None


def _flank(pos: Cell, axis: int, step: int) -> Cell:
    x, y, z = pos
    return (x + step, y, z) if axis == 0 else (x, y, z + step)


def corridor_owners(start: Cell, target: Cell, original: frozenset[Cell], keys) -> frozenset[Cell]:
    """Reserve only short stock-level side bands in the original signed cut."""
    axes = _axes(start, target)
    if axes is None:
        return frozenset()
    side, _ = axes
    offset = target[side] - start[side]
    allowed = set(keys)
    if offset:
        # Both leaves and the whole swept rectangle must already fit
        # the ordinary query. No extra owner or section for a skew opening.
        band = standing_box(start, target).owners
        return band if band <= original and all(signed_section(p) in allowed for p in band) else frozenset()
    out = frozenset()
    for step in (-1, 1):
        try:
            band = standing_box(_flank(start, side, step), target).owners
        except ValueError:
            continue
        if all(signed_section(pos) in allowed for pos in band) and len(original | out | band) <= 4096:
            out |= band
    return out


def _door_state(row):
    if row is None or row[1] is not None:
        return None
    runtime = row[0]
    state = vanilla_block_state(runtime, hashed=True)
    if state is None or state.name not in _WOODEN_DOORS:
        return None
    properties = _vanilla_state_properties(state.name, runtime, hashed=True)
    if (set(properties) != {*_BITS, _FACING} or properties[_FACING] not in _OPEN_SIDE
            or any(type(properties[k]) is not int or properties[k] not in (0, 1) for k in _BITS)):
        return None
    ids = _lookup_state_ids(state.name, properties)
    return (state.name, properties) if ids is not None and ids[1] == runtime else None


def _open_leaf(rows: Rows, lower: Cell, side: int, positive: bool):
    upper = lower[0], lower[1] + 1, lower[2]
    low, high = _door_state(rows.get(lower)), _door_state(rows.get(upper))
    if low is None or high is None or low[0] != high[0]:
        return None
    lo, hi = low[1], high[1]
    if ((lo["upper_block_bit"], hi["upper_block_bit"]) != (0, 1)
            or lo["open_bit"] != 1 or lo[_FACING] != hi[_FACING]):
        return None
    # Upper open and lower hinge can be stale. Validate their typed values,
    # but derive the effective side from LOWER open/facing + UPPER hinge.
    axis, hinge_zero_positive = _OPEN_SIDE[lo[_FACING]]
    if axis != side or (hinge_zero_positive ^ bool(hi["door_hinge_bit"])) != positive:
        return None
    box = [0., 0., 0., 1., 1., 1.]
    box[axis if positive else axis+3] = (1. - _THICKNESS) if positive else _THICKNESS
    material_facing = low[0], lo[_FACING]
    return material_facing, tuple(LocalShapeHalf(pos, rows[pos][0], (tuple(box),)) for pos in (lower, upper))


def _in_line_phase(start, target, ready, look, rows, axes, *, max_frames, work_budget):
    """Cross one or two in-line leaves before turning in a proved exit row."""
    side, forward = axes
    offset = target[side] - start[side]

    sign = 1 if target[forward] > start[forward] else -1
    exit_cell = _flank(target, side, -offset)
    owners = standing_box(start, exit_cell).owners | standing_box(exit_cell, target).owners
    if not owners <= rows.keys():
        raise NoDryRoute("level_corridor_missing_owner")
    # Resolve every observed leaf independently. Never reinterpret half a
    # portal, an adjacent double leaf, or a door outside the common lane.
    door_cells = {pos for pos in owners if (state := vanilla_block_state(rows[pos][0], hashed=True))
                  is not None and state.name.endswith("_door")}
    resolved = []
    if len(door_cells) not in (2, 4):
        raise NoDryRoute("level_corridor_unproved")
    for along in range(start[forward] + sign, target[forward], sign):
        work_budget.spend()
        cell = list(start)
        cell[forward] = along
        lower = tuple(cell)
        if lower not in door_cells:
            continue
        upper = lower[0], lower[1] + 1, lower[2]
        if upper not in door_cells:
            raise NoDryRoute("level_corridor_unproved")
        for positive in (False, True):
            leaf = _open_leaf(rows, lower, side, positive)
            if leaf is not None:
                if resolved and (abs(along - resolved[-1][0]) < 2
                                 or (positive, leaf[0][1]) != resolved[-1][1:3]):
                    raise NoDryRoute("level_corridor_unproved")
                resolved.append((along, positive, leaf[0][1], leaf[1]))
                door_cells.difference_update((lower, upper))
                break
        else:
            raise NoDryRoute("level_corridor_unproved")
    if door_cells or not resolved:
        raise NoDryRoute("level_corridor_unproved")

    first, positive, _, _ = resolved[0]
    last = resolved[-1][0]
    local_pairs = tuple(halves for _, _, _, halves in resolved)
    clearance = _MARGIN + _SEPARATION
    cross = start[side]
    # Intersect safe center space against both the real panel and the
    # opposite jamb. The aperture width is 1 - 3/16, not an air cell.
    lo = cross + (0. if positive else _THICKNESS) + clearance
    hi = cross + (1. - _THICKNESS if positive else 1.) - clearance
    if lo >= hi:
        raise NoDryRoute("level_corridor_unproved")
    mid = (lo + hi) / 2
    start_v, end_v = start[forward], target[forward]
    entry, exit = start_v + .5, end_v + .5
    near, far = (first, last + 1) if sign > 0 else (first + 1, last)
    if (near - entry) * sign <= clearance or (exit - far) * sign <= clearance:
        raise NoDryRoute("level_corridor_no_turn_space")

    def xz(cross, along):
        return (cross, along) if side == 0 else (along, cross)

    def limits(c0, f0, c1, f1):
        return (*xz(c0, f0), *xz(c1, f1))

    before = (start_v, near - clearance) if sign > 0 else (near + clearance, start_v + 1.)
    after = (far + clearance, end_v + 1.) if sign > 0 else (end_v, far - clearance)
    target_cross = target[side] + .5
    if offset:
        # Restrict the full lateral lane to the target row after the body's
        # trailing edge has cleared the door, including braking and rounding.
        turn_slack = .5 - clearance
        after = max(after[0], exit-turn_slack), min(after[1], exit+turn_slack)
    low, high = sorted((start_v, end_v))
    legs = (
        LevelWaypoint(xz(mid, entry), (start, start), limits(cross, before[0], cross + 1., before[1])),
        LevelWaypoint(xz(mid, exit), (start, exit_cell), limits(lo, low, hi, high + 1.)),
        LevelWaypoint(xz(target_cross, exit), (exit_cell, target),
                      limits(min(cross, target[side]), after[0], max(cross, target[side])+1., after[1])),
    )
    phase = _compile_level_waypoint_phase(legs, {p: rows[p] for p in owners}, owners, ready, look,
                                          max_frames=max_frames, local_pairs=lambda _: local_pairs)
    return LevelCorridorRoute(legs, owners), phase, local_pairs


def compile_corridor(start, target, ready, look, rows: Rows, *, max_frames, work_budget):
    axes = _axes(start, target)
    if axes is None:
        raise NoDryRoute("level_corridor_unproved")
    side, forward = axes
    sign = 1 if target[forward] > start[forward] else -1
    offset = target[side] - start[side]
    scope = None
    shifts = (offset,) if offset else (-1, 1)
    for shift in shifts:
        other_start = _flank(start, side, shift)
        other_end = _flank(target, side, -shift if offset else shift)
        footprint = (start if offset else other_start, target)
        band = standing_box(*footprint).owners
        if not band <= rows.keys():
            continue
        for along in range(start[forward] + sign, target[forward], sign):
            work_budget.spend()
            center = list(start)
            center[forward] = along
            a = tuple(center)
            b = _flank(a, side, shift)
            a, b = sorted((a, b), key=lambda p: p[side])
            left, right = _open_leaf(rows, a, side, False), _open_leaf(rows, b, side, True)
            # Both outward leaves must also agree on material and facing.
            if left is None or right is None or left[0] != right[0]:
                continue
            if scope is not None:
                raise NoDryRoute("level_corridor_multiple_portals")
            scope = (a, left[1], right[1], other_start, other_end, footprint)
    if scope is None:
        route, phase, _ = _in_line_phase(start, target, ready, look, rows, axes,
                                         max_frames=max_frames, work_budget=work_budget)
        return route, phase.frames
    a, left, right, other_start, other_end, footprint = scope
    seam = a[side] + 1.
    side_center = target[side] + .5
    entry, exit = start[forward] + .5, target[forward] + .5
    # Side boxes are certified to face outwards. Compute the retained
    # center band from the leaf faces after inclusion of model margin.
    lateral_clear = 1. - _THICKNESS - _MARGIN - _SEPARATION
    half = min(_CENTER_BAND, lateral_clear)
    near = a[forward] if sign > 0 else a[forward]+1.
    far = a[forward]+1. if sign > 0 else a[forward]
    if ((near-entry)*sign <= _MARGIN + _SEPARATION
            or (exit-far)*sign <= _MARGIN + _SEPARATION):
        raise NoDryRoute("level_corridor_no_turn_space")

    def xz(cross, along):
        return (cross, along) if side == 0 else (along, cross)
    def bounds(s0, f0, s1, f1):
        return (*xz(s0,f0), *xz(s1,f1))
    # Intersect the stock footprint lanes with these strictly conservative
    # portal rectangles. Entire pre-/post-turn sweep stays clear, not just
    # the angular turn point. No arbitrary waypoint or obstacle inflation
    # can shrink the existing compiler envelope.
    f0, f1 = sorted((entry, exit))
    exit_lo = far + _MARGIN + _SEPARATION if sign > 0 else exit-.5
    exit_hi = exit+.5 if sign > 0 else far - _MARGIN - _SEPARATION
    # The full compiler footprint remains in force even where our limits
    # are wider along travel: a stop may brake slightly beyond an anchor.
    entry_limits = None
    if offset:
        # Keep the entire turn lane, including braking carry and packed
        # endpoints, in its end row with explicit positive separation.
        # This narrows center-space only, not the existing body envelope.
        turn_slack = .5 - _MARGIN - _SEPARATION
        entry_limits = bounds(seam-1., entry-turn_slack, seam+1., entry+turn_slack)
        exit_lo, exit_hi = max(exit_lo, exit-turn_slack), min(exit_hi, exit+turn_slack)
    legs = (
        LevelWaypoint(xz(seam, entry), (other_start, start), entry_limits),
        LevelWaypoint(xz(seam, exit), footprint,
                      bounds(seam-half, f0-.5, seam+half, f1+.5)),
        LevelWaypoint(xz(side_center, exit), (other_end, target),
                      bounds(side_center-1.5, exit_lo, side_center+1.5, exit_hi)),
    )
    owners = waypoint_owners(legs)
    if not owners <= rows.keys():
        raise NoDryRoute("level_corridor_missing_owner")
    frames = compile_level_waypoints(legs, {k: rows[k] for k in owners}, owners, ready, look,
                                     max_frames=max_frames, local_pairs=lambda _: (left,right))
    return LevelCorridorRoute(legs,owners), frames


@dataclass(frozen=True, slots=True)
class OpenPassageRiseRoute:
    dependencies: frozenset[Cell]


def _settled_rise_lane(rows, lip, landing, center, local_pairs):
    roles = rise_envelope(lip, landing)
    if not roles.owners <= rows.keys():
        raise NoDryRoute("passage_rise_missing_owner")
    dry_body = frozenset((lip, landing))
    unknown = set()
    fit = fit_roles(roles, rows, dry_body=dry_body, _unproven=unknown)
    lane = _lane(lip, landing)
    if fit is TerrainFit.CLEAR:
        return lane, roles.owners
    pairs = tuple(pair for pair in local_pairs if any(half.owner in unknown for half in pair))
    if (fit is not TerrainFit.UNKNOWN or not pairs
            or unknown != {half.owner for pair in pairs for half in pair}
            or unknown & (roles.support | roles.body)):
        raise NoDryRoute("passage_rise_geometry_unproved")
    # Exclude the owner's entire block horizontally, including when the
    # rising body extends above the level shape check. Keep all dependencies.
    end = landing[0] + .5, landing[2] + .5
    for pos in sorted(unknown):
        lane = _separate_halo_cell(lane, center, end, pos, reason="passage_rise_shape_contact")
    remaining = _check_local_pairs({pos: rows[pos] for pos in roles.owners}, roles,
                                   lip[1], (lane,), lambda _: pairs)
    if fit_roles(remaining, rows, dry_body=dry_body) is not TerrainFit.CLEAR:
        raise NoDryRoute("passage_rise_geometry_unproved")
    return lane, roles.owners


def compile_open_passage_rise(start, target, ready, look, rows, *, max_frames, work_budget):
    """Compose one settled rise after an in-line portal on the original cut."""
    axes = _axes(start, target)
    raised = target[0], target[1] + 1, target[2]
    if (axes is None or raised[1] > 317
            or fit_standing(raised, raised, rows) is not TerrainFit.CLEAR):
        raise NoDryRoute("passage_rise_unproved")
    _, forward = axes
    sign = 1 if target[forward] > start[forward] else -1
    direction = (sign, 0, 0) if forward == 0 else (0, 0, sign)
    opposite = tuple(-d for d in direction)
    bounds = (min(start[0], target[0]), min(start[2], target[2]),
              max(start[0], target[0]), max(start[2], target[2]))
    for along in range(start[forward] + 2 * sign, target[forward], sign):
        work_budget.spend()
        lip = tuple(along if i == forward else c for i, c in enumerate(start))
        upper = _flank(lip, forward, sign)
        landing = upper[0], raised[1], upper[2]
        if fit_standing(landing, landing, rows) is not TerrainFit.CLEAR:
            continue
        try:
            prefix, phase, pairs = _in_line_phase(start, lip, ready, look, rows, axes,
                                                  max_frames=max_frames, work_budget=work_budget)
            lane, rise_owners = _settled_rise_lane(rows, lip, landing,
                                                   phase.terminal.center(phase.origin), pairs)
            eye_offset = phase.frames[-1].position[1] - lip[1]

            def continuation(tail):
                state = yield from _settled_rise_launch(phase.terminal, phase.origin, lip, landing,
                                                        eye_offset, center_lane=lane)
                if tail is not None:
                    yield from _flat_frames(tail, phase.origin, state, eye_offset=eye_offset)

            tails = (None,) if landing == raised else islice(dry_route_candidates(
                rows, landing, raised, bounds, excluded_heading=opposite, work_budget=work_budget), 3)
            for tail in tails:
                deps = prefix.dependencies | rise_owners
                if tail is not None:
                    deps |= _route_owners(tail)
                if not deps <= rows.keys():
                    continue
                frames = list(phase.frames)
                try:
                    for frame in continuation(tail):
                        if len(frames) == max_frames:
                            raise NoDryMotion("input_budget")
                        frames.append(frame)
                    if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
                        raise NoDryMotion("forward_reentry_unproved")
                except NoDryMotion:
                    continue
                return OpenPassageRiseRoute(deps), tuple(frames)
        except (NoDryRoute, NoDryMotion) as error:
            if str(error) == "planning_budget":
                raise
    raise NoDryRoute("passage_rise_unproved")
