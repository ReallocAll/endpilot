"""A bounded single portal on one signed, already registered dry level.

Geometry source for p2225: CloudburstMC/Data 0021592 (Apache-2.0),
as indexed by LiteLDev/bedboo 1d8d2ae packages/bedrock-data/NOTICE.md.
EndPilot's stock spruce calibration observed two opposed open leaves,
including stale upper open bits. No shapes are inferred for other kinds.
"""
from dataclasses import dataclass

from ._navigation_motion import NoDryMotion, _LANE_HALF_WIDTH, _LANE_MARGIN
from ._navigation_plan import NoDryRoute
from ._navigation_terrain import Cell, Rows, signed_section, standing_box
from ._navigation_waypoints import LevelWaypoint, LocalShapeHalf, compile_level_waypoints, waypoint_owners
from .block_data import _lookup_state_ids, _vanilla_state_properties, vanilla_block_state

_SPRUCE = "minecraft:spruce_door"
_FACING = "minecraft:cardinal_direction"
_BITS = ("open_bit", "upper_block_bit", "door_hinge_bit")
# Independently bounded search. No dynamic or multi-portal search.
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


def _spruce_state(row):
    if row is None or row[1] is not None:
        return None
    runtime = row[0]
    state = vanilla_block_state(runtime, hashed=True)
    if state is None or state.name != _SPRUCE:
        return None
    properties = _vanilla_state_properties(_SPRUCE, runtime, hashed=True)
    if (set(properties) != {*_BITS, _FACING} or properties[_FACING] not in _OPEN_SIDE
            or any(type(properties[k]) is not int or properties[k] not in (0, 1) for k in _BITS)):
        return None
    ids = _lookup_state_ids(_SPRUCE, properties)
    return properties if ids is not None and ids[1] == runtime else None


def _open_leaf(rows: Rows, lower: Cell, side: int, positive: bool):
    upper = lower[0], lower[1] + 1, lower[2]
    lo, hi = _spruce_state(rows.get(lower)), _spruce_state(rows.get(upper))
    if (lo is None or hi is None or (lo["upper_block_bit"], hi["upper_block_bit"]) != (0, 1)
            or lo["open_bit"] != 1 or lo[_FACING] != hi[_FACING]):
        return None
    # Upper open and lower hinge can be stale. Validate their typed values,
    # but derive the effective side from LOWER open/facing + UPPER hinge.
    axis, hinge_zero_positive = _OPEN_SIDE[lo[_FACING]]
    if axis != side or (hinge_zero_positive ^ bool(hi["door_hinge_bit"])) != positive:
        return None
    box = [0., 0., 0., 1., 1., 1.]
    box[axis if positive else axis+3] = (1. - _THICKNESS) if positive else _THICKNESS
    return lo[_FACING], tuple(LocalShapeHalf(pos, rows[pos][0], (tuple(box),)) for pos in (lower, upper))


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
            if left is None or right is None or left[0] != right[0]:
                continue
            if scope is not None:
                raise NoDryRoute("level_corridor_multiple_portals")
            scope = (a, left[1], right[1], other_start, other_end, footprint)
    if scope is None:
        raise NoDryRoute("level_corridor_unproved")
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
