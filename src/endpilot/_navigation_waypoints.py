"""Optional pure compiler seam for level, continuous cardinal waypoints.

No action entry point: the caller must register all owners before a read,
retain invalidation, and provide the original stock opening. No partial shape
is admitted by default; opt-in proofs keep the entire floor/body/halo registered.
"""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from math import floor, hypot, isfinite
from types import MappingProxyType

from ._navigation_motion import (
    Box, DryFrame, Heading, NoDryMotion, XZ, XYZ, _State, _aim_effort,
    _bounded_motion, _frame, _forward_reentry_spans, _ground_step, _inside,
    _lane, _wire_center, _FULL_EFFORTS, _SOFT_EFFORTS, _GOAL_RADIUS,
    _GROUND_ACCELERATION, _GROUND_DRAG, _LANE_HALF_WIDTH, _LANE_MARGIN,
    _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS,
    opening_reverse,
)
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, fit_roles, section_group, standing_box
from .block_data import vanilla_block_state


@dataclass(frozen=True, slots=True)
class LevelWaypoint:
    target: XZ
    # Opposite corners of the whole dry grounded footprint, not a path.
    footprint: tuple[Cell, Cell]
    # Optional stricter *center-space* corridor. Never grants clearance.
    limits: Box | None = None


type LocalBox = tuple[float, float, float, float, float, float]


@dataclass(frozen=True, slots=True)
class LocalShapeHalf:
    owner: Cell
    runtime: int
    boxes: tuple[LocalBox, ...]


# A trusted, independent resolver must prove both actual stock identities and
# their state relationship. No resolver is installed in the product.
type LocalPairResolver = Callable[[Rows], tuple[tuple[LocalShapeHalf, LocalShapeHalf], ...]]


def _check_local_pairs(rows: Rows, roles: TerrainRoles, feet: int, lanes: tuple[Box, ...],
                       resolver: LocalPairResolver) -> TerrainRoles:
    if rows.keys()!=roles.owners:
        raise NoDryMotion("waypoint_geometry_unproven")
    pairs=resolver(MappingProxyType(dict(rows)))
    if type(pairs) is not tuple or len(pairs)>len(roles.owners)//2:
        raise NoDryMotion("invalid_waypoint_local_pairs")
    resolved=set()
    inset=_LANE_HALF_WIDTH+_LANE_MARGIN
    for pair in pairs:
        if (type(pair) is not tuple or len(pair)!=2 or any(type(h) is not LocalShapeHalf for h in pair)
                or any(type(h.owner) is not tuple or len(h.owner)!=3
                       or any(type(a) is not int for a in h.owner) for h in pair)):
            raise NoDryMotion("invalid_waypoint_local_pair")
        lower,upper=pair
        x,y,z=lower.owner
        if upper.owner!=(x,y+1,z):
            raise NoDryMotion("invalid_waypoint_local_pair")
        kind=None
        for half in pair:
            pos=half.owner
            if (pos in resolved or pos not in roles.owners or pos in roles.support
                    or type(half.runtime) is not int or rows[pos]!=(half.runtime,None)
                    or type(half.boxes) is not tuple or not 1<=len(half.boxes)<=8):
                raise NoDryMotion("waypoint_local_pair_unproved")
            state=vanilla_block_state(half.runtime,hashed=True)
            if state is None or state.is_air or (kind is not None and state.name!=kind):
                raise NoDryMotion("waypoint_local_pair_unproved")
            kind=state.name
            x,y,z=pos
            for box in half.boxes:
                if (type(box) is not tuple or len(box)!=6
                        or any(type(v) not in (int,float) or not 0<=v<=1 for v in box)
                        or any(a>=b for a,b in zip(box[:3],box[3:],strict=True))):
                    raise NoDryMotion("invalid_waypoint_local_box")
                x0,y0,z0,x1,y1,z1=box
                # Cover both original stock body owner rows. Use the whole
                # convex center lane, including turn overlap, not only the
                # sampled anchors. Horizontal contact is not clearance.
                if y+y1>feet and y+y0<feet+2 and any(
                        x+x0<=a[2]+inset and x+x1>=a[0]-inset
                        and z+z0<=a[3]+inset and z+z1>=a[1]-inset for a in lanes):
                    raise NoDryMotion("waypoint_local_shape_collision")
            resolved.add(pos)
    # Local shapes prove only these body/halo owners; full support and all
    # other owners still use the unchanged ordinary terrain contract.
    return TerrainRoles(roles.owners-resolved, roles.support, roles.body-resolved)


# p2225 stock collision bounds across all connection/orientation states.
# These bounds prove only noncontact, never body clearance or footing.
_HALO_HEIGHT = {
    "minecraft:oak_fence": 1.5,
    "minecraft:spruce_fence": 1.5,
    "minecraft:oak_stairs": 1.,
    "minecraft:spruce_stairs": 1.,
    "minecraft:birch_stairs": 1.,
}
_HALO_SEPARATION = 1 / 64


def _separate_halo_cell(lane: Box, a: XZ, b: XZ, cell: Cell, *, reason: str) -> Box:
    margin = _LANE_HALF_WIDTH + _LANE_MARGIN
    x, _, z = cell
    low = (x - margin, z - margin)
    high = (x + 1. + margin, z + 1. + margin)
    if any(lane[i + 2] < low[i] or lane[i] > high[i] for i in (0, 1)):
        return lane
    # Narrow the *center* lane on a side that keeps both endpoints. Every
    # intermediate nominal and wire-rounded center must still stay inside
    # this narrower lane; neither the body margin nor the block envelope is shrunk.
    anchors = (a, b, _wire_center(a), _wire_center(b))
    for i in (0, 1):
        cut = list(lane)
        if max(p[i] for p in anchors) <= low[i] - _HALO_SEPARATION:
            cut[i + 2] = min(cut[i + 2], low[i] - _HALO_SEPARATION)
        elif min(p[i] for p in anchors) >= high[i] + _HALO_SEPARATION:
            cut[i] = max(cut[i], high[i] + _HALO_SEPARATION)
        else:
            continue
        if all(_inside(p, tuple(cut)) for p in anchors):
            return tuple(cut)
    raise NoDryMotion(reason)


def _separate_known_halo(roles: TerrainRoles, rows: Rows, feet: int,
                         lanes: list[Box], points: tuple[XZ, ...]) -> frozenset[Cell]:
    separated = set()
    for cell in sorted(roles.owners - roles.support - roles.body):
        row = rows.get(cell)
        if type(row) is not tuple or len(row) != 2 or type(row[0]) is not int or row[1] is not None:
            continue
        state = vanilla_block_state(row[0], hashed=True)
        height = _HALO_HEIGHT.get(state.name) if state is not None else None
        if (height is None or state.unresolved_overhang
                or not state.collision_boxes or not all(
                    0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= height and 0 <= z0 < z1 <= 1
                    for x0, y0, z0, x1, y1, z1 in state.collision_boxes)):
            continue
        if cell[1] + height >= feet and cell[1] <= feet + 2.:
            for i, (a, b) in enumerate(pairwise(points)):
                reason = ("waypoint_fence_envelope_contact" if height == 1.5
                          else "waypoint_stair_envelope_contact")
                lanes[i] = _separate_halo_cell(lanes[i], a, b, cell, reason=reason)
        separated.add(cell)
    return frozenset(separated)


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


    return state


@dataclass(frozen=True, slots=True)
class _LevelWaypointPhase:
    frames: tuple[DryFrame, ...]
    origin: XZ
    terminal: _State


def compile_level_waypoints(legs: tuple[LevelWaypoint, ...], rows: Rows,
                            registered_owners: frozenset[Cell], ready: XYZ,
                            look: tuple[float, float], *, max_frames: int = 160,
                            local_pairs: LocalPairResolver | None = None) -> tuple[DryFrame, ...]:
    """Compile one original level route; no sending, arrival, or continuation."""
    return _compile_level_waypoint_phase(legs, rows, registered_owners, ready, look,
                                         max_frames=max_frames, local_pairs=local_pairs).frames


def _compile_level_waypoint_phase(legs, rows, registered_owners, ready, look, *,
                                  max_frames, local_pairs):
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
    lanes = []
    for leg in legs:
        if (len(leg.target) != 2 or not all(map(isfinite, leg.target))
                or any(p[1] != feet for p in leg.footprint)):
            raise NoDryMotion("waypoint_needs_level_corridor")
        lanes.append(_corridor(leg))
    points = (origin, *(leg.target for leg in legs))
    separated = _separate_known_halo(roles, rows, feet, lanes, points)
    remaining = roles if local_pairs is None else _check_local_pairs(rows, roles, feet, tuple(lanes), local_pairs)
    if fit_roles(TerrainRoles(remaining.owners - separated, remaining.support, remaining.body), rows) is not TerrainFit.CLEAR:
        raise NoDryMotion("waypoint_geometry_unproven")
    headings = tuple(_direction(a, b) for a, b in pairwise(points))
    if headings[0] == opening_reverse(look)[::2] or any(
            a * c + b * d for (a, b), (c, d) in pairwise(headings)):
        raise NoDryMotion("waypoint_turn_outside_supported_range")
    for (a, b), lane in zip(pairwise(points), lanes, strict=True):
        if not all(_inside(p, lane) and _inside(_wire_center(p), lane) for p in (a, b)):
            raise NoDryMotion("waypoint_target_outside_corridor")

    def build(soft):
        terminal = None

        def program():
            nonlocal terminal
            terminal = yield from _waypoint_frames(legs, lanes, headings, origin, feet, soft)

        frames = _bounded_motion(program(), ready, look, max_frames)
        assert terminal is not None
        return _LevelWaypointPhase(frames, origin, terminal)

    phase = build(frozenset())
    if soft := _forward_reentry_spans(phase.frames[_OPENING_NEUTRALS:]):
        phase = build(soft)
        if _forward_reentry_spans(phase.frames[_OPENING_NEUTRALS:]):
            raise NoDryMotion("forward_reentry_unproved")
    return phase
