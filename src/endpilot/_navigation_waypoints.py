"""Optional pure compiler seam for level, continuous cardinal waypoints.

No action entry point: the caller must register all owners before a read,
retain invalidation, and provide the original stock opening. Partial shapes
are not admitted here; every corridor's entire floor/body/halo is proved.
"""

from dataclasses import dataclass
from itertools import pairwise
from math import floor, hypot, isfinite

from ._navigation_motion import (
    Box, DryFrame, Heading, NoDryMotion, XZ, XYZ, _State, _aim_effort,
    _bounded_motion, _frame, _forward_reentry_spans, _ground_step, _inside,
    _lane, _wire_center, _FULL_EFFORTS, _SOFT_EFFORTS, _GOAL_RADIUS,
    _GROUND_ACCELERATION, _GROUND_DRAG, _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS,
    opening_reverse,
)
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, fit_roles, section_group, standing_box


@dataclass(frozen=True, slots=True)
class LevelWaypoint:
    target: XZ
    # Opposite corners of the whole dry grounded footprint, not a path.
    footprint: tuple[Cell, Cell]
    # Optional stricter *center-space* corridor. Never grants clearance.
    limits: Box | None = None


def _waypoint_roles(legs: tuple[LevelWaypoint, ...]) -> TerrainRoles:
    if type(legs) is not tuple or not 1 <= len(legs) < _MAX_PROGRAM_FRAMES:
        raise NoDryMotion("invalid_waypoint_count")
    owners, support, body = set(), set(), set()
    work = 0
    feet = None
    for leg in legs:
        if (type(leg) is not LevelWaypoint or type(leg.footprint) is not tuple or len(leg.footprint) != 2
                or any(type(p) is not tuple or len(p) != 3 for p in leg.footprint)):
            raise NoDryMotion("invalid_waypoint_footprint")
        try:
            roles = standing_box(*leg.footprint)
        except ValueError as exc:
            raise NoDryMotion("invalid_waypoint_footprint") from exc
        level = leg.footprint[0][1]
        if feet is not None and feet != level:
            raise NoDryMotion("waypoint_needs_level_corridor")
        feet = level
        work += len(roles.owners)
        if work > 4096:
            raise NoDryMotion("waypoint_owner_work_budget")
        owners.update(roles.owners)
        support.update(roles.support)
        body.update(roles.body)
    owners = frozenset(owners)
    if section_group(owners) is None:
        raise NoDryMotion("waypoint_section_scope")
    return TerrainRoles(owners, frozenset(support), frozenset(body))


def waypoint_owners(legs: tuple[LevelWaypoint, ...]) -> frozenset[Cell]:
    """Declare every support, body, and halo row before one signed read."""
    return _waypoint_roles(legs).owners


def _intersect(a: Box, b: Box) -> Box:
    c = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    if c[0] > c[2] or c[1] > c[3]:
        raise NoDryMotion("waypoint_corridors_disjoint")
    return c


def _corridor(leg: LevelWaypoint) -> Box:
    lane = _lane(*leg.footprint)
    if leg.limits is None:
        return lane
    if (len(leg.limits) != 4 or not all(map(isfinite, leg.limits))
            or leg.limits[0] > leg.limits[2] or leg.limits[1] > leg.limits[3]):
        raise NoDryMotion("invalid_waypoint_limits")
    return _intersect(lane, leg.limits)


def _direction(a: XZ, b: XZ) -> Heading:
    x, z = b[0] - a[0], b[1] - a[1]
    if bool(x) == bool(z):
        raise NoDryMotion("waypoint_needs_cardinal_motion")
    return (x > 0) - (x < 0), (z > 0) - (z < 0)


def _both_inside(state: _State, origin: XZ, lane: Box) -> bool:
    p = state.center(origin)
    return _inside(p, lane) and _inside(_wire_center(p), lane)


def _near(state: _State, origin: XZ, target: XZ) -> bool:
    p = state.center(origin)
    return all(hypot(x - target[0], z - target[1]) <= _GOAL_RADIUS
               for x, z in (p, _wire_center(p)))


def _waypoint_frames(legs, lanes, headings, origin, feet, soft):
    state = _State()
    for i, (leg, lane, heading) in enumerate(zip(legs, lanes, headings, strict=True)):
        final = i + 1 == len(legs)
        overlap = None if final else _intersect(lane, lanes[i + 1])
        choices = _SOFT_EFFORTS if i in soft else _FULL_EFFORTS
        axis = 0 if heading[0] else 1
        while True:
            # The previous nominal AND packed positions must also share
            # this convex lane. Endpoint checks across unrelated lanes
            # would not prove continuous clearance at a corner.
            if not _both_inside(state, origin, lane):
                raise NoDryMotion("waypoint_segment_leaves_clear_lane")
            effort = _aim_effort(state, origin, leg.target, heading, choices=choices)
            state = _ground_step(state, heading, effort, origin, lane)
            yield _frame(state, origin, heading, effort, feet)
            if final:
                if not effort and state.carry == (0., 0.):
                    if not _near(state, origin, leg.target):
                        raise NoDryMotion("waypoint_outside_terminal_goal")
                    break
            elif (_near(state, origin, leg.target)
                  and _both_inside(state, origin, overlap)
                  and not _aim_effort(state, origin, leg.target, heading, choices=choices)):
                while abs(state.carry[axis]) > _GROUND_ACCELERATION * _GROUND_DRAG:
                    state = _ground_step(state, heading, 0., origin, overlap)
                    yield _frame(state, origin, heading, 0., feet)
                if not _near(state, origin, leg.target) or state.carry == (0., 0.):
                    raise NoDryMotion("waypoint_turn_needs_restart")
                break
            elif not effort and state.carry == (0., 0.):
                raise NoDryMotion("waypoint_turn_stalled")


def compile_level_waypoints(legs: tuple[LevelWaypoint, ...], rows: Rows,
                            registered_owners: frozenset[Cell], ready: XYZ,
                            look: tuple[float, float], *, max_frames: int = 160) -> tuple[DryFrame, ...]:
    """Compile one original level route; no sending, arrival, or continuation."""
    if (type(max_frames) is not int or not _OPENING_NEUTRALS < max_frames <= _MAX_PROGRAM_FRAMES
            or len(ready) != 3 or len(look) != 2 or not all(map(isfinite, (*ready, *look)))):
        raise NoDryMotion("invalid_waypoint_opening")
    origin = ready[::2]
    feet = round(ready[1] - 1.62)
    if (origin != tuple(floor(v) + .5 for v in origin)
            or abs(ready[1] - 1.62 - feet) > 2**-14):
        raise NoDryMotion("waypoint_needs_centered_opening")
    roles = _waypoint_roles(legs)
    if (type(registered_owners) is not frozenset or roles.owners != registered_owners
            or not rows.keys() <= registered_owners):
        raise NoDryMotion("waypoint_owner_scope")
    if fit_roles(roles, rows) is not TerrainFit.CLEAR:
        raise NoDryMotion("waypoint_geometry_unproven")
    lanes = []
    for leg in legs:
        if (len(leg.target) != 2 or not all(map(isfinite, leg.target))
                or any(p[1] != feet for p in leg.footprint)):
            raise NoDryMotion("waypoint_needs_level_corridor")
        lanes.append(_corridor(leg))
    points = (origin, *(leg.target for leg in legs))
    headings = tuple(_direction(a, b) for a, b in pairwise(points))
    if headings[0] == opening_reverse(look)[::2] or any(
            a * c + b * d for (a, b), (c, d) in pairwise(headings)):
        raise NoDryMotion("waypoint_turn_outside_supported_range")
    for (a, b), lane in zip(pairwise(points), lanes, strict=True):
        if not all(_inside(p, lane) and _inside(_wire_center(p), lane) for p in (a, b)):
            raise NoDryMotion("waypoint_target_outside_corridor")

    def build(soft):
        return _bounded_motion(_waypoint_frames(legs, lanes, headings, origin, feet, soft),
                               ready, look, max_frames)

    frames = build(frozenset())
    if soft := _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
        frames = build(soft)
        if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
            raise NoDryMotion("forward_reentry_unproved")
    return frames
