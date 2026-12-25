"""Build one exact dry action without granting session authority.

The session must authorize a current original opening and signed terrain receipt,
watch required and promoted terrain owners, and submit frames through its one owned input driver.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import islice, pairwise
from math import floor, isfinite

from ._navigation_corridor import (
    LevelCorridorRoute, OpenPassageRiseRoute, compile_corridor, compile_open_passage_rise, corridor_owners,
)
from ._navigation_frontier import LocalFinish, finish_frontier, finish_near_frontier, _route_owners
from ._navigation_motion import (DryFrame, NoDryMotion, XYZ, _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS,
                                 compile_dry_motion, compile_dry_resume, opening_reverse)
from ._navigation_plan import (DryRoute, DryWorkBudget, GroundBounds, NoDryRoute, PendingSandRoute,
                               dry_route_candidates)
from ._navigation_sections import SectionQuery
from ._navigation_sand import (_SAND, _GRAVEL, UnprovedSand, AdjacentSandObservation, ExperimentalPhaseContext, adjacent_sand_need,
                               prove_sand_backing, reserve_sand_descendants, sand_route_dependencies)
from ._navigation_terrain import (Cell, Rows, TerrainFit, TerrainRoles, _dry_primary, _dry_states,
                                  fit_roles, fit_rise, fit_standing, section_group, signed_section, standing_box, rise_envelope,
                                  complete_cluster_departure)
from .navigation import FootGoal, NearXZGoal, XZGoal
from .protocol import Protocol, RawPacket


@dataclass(frozen=True, slots=True)
class DryStage:
    start: Cell
    end: Cell
    query: SectionQuery
    base_owners: frozenset[Cell] | None = None
    fringe_bounds: GroundBounds | None = None
    backing_extra: frozenset[Cell] = frozenset()

    @property
    def ordinary_owners(self) -> frozenset[Cell]:
        return self.query.owners - self.backing_extra

    @property
    def required_owners(self) -> frozenset[Cell]:
        return self.query.owners if self.base_owners is None else self.base_owners

    @property
    def base_query(self) -> SectionQuery:
        return self.query if self.base_owners is None else SectionQuery(self.base_owners)


def _reserve_floor_backing(query: SectionQuery, floors: frozenset[Cell]):
    try:
        extra = reserve_sand_descendants(query.owners, floors, global_remaining=4096 - len(query.owners))
    except UnprovedSand:
        return query, None
    if extra:
        try:
            extended = SectionQuery(query.owners | extra)
        except ValueError:
            return query, None
        if extended.keys != query.keys:
            return query, None
        return extended, extra
    return query, extra


def _reserve_near_fringe(query: SectionQuery, start: Cell, goal: NearXZGoal,
                         floors: frozenset[Cell], *, adjacent_backing: bool) -> SectionQuery:
    """Reserve complete level columns inside the already declared signed group."""
    radius = floor(goal.radius)
    if not radius:
        return query
    keys = query.keys
    x, y, z = start
    gx, gz = goal.position
    x0 = max(min(x, gx-radius)-1, min(key[0] for key in keys)*16)
    x1 = min(max(x, gx+radius)+1, max(key[0] for key in keys)*16+15)
    z0 = max(min(z, gz-radius)-1, min(key[2] for key in keys)*16)
    z1 = min(max(z, gz+radius)+1, max(key[2] for key in keys)*16+15)
    level = frozenset((a, h, c) for a in range(x0, x1+1) for c in range(z0, z1+1)
                      for h in range(y-1, y+3))
    extra = level - query.owners
    # An old axial sand route may ask for a lower signed row. Its maximum
    # complete descendant scope is 16 owners per original floor column.
    # Do not let an optional horizontal fringe consume that authorization.
    reserve = len(floors)*16 if adjacent_backing and (x == gx or z == gz) else 0
    if (not extra or len(query.owners) + len(extra) + reserve > 4096
            or any(signed_section(pos) not in keys for pos in extra)):
        return query
    return SectionQuery(query.owners | extra, opening_fringe=extra)


def _widen_axial_stages(stages: tuple[DryStage, ...], start: Cell, target: Cell,
                        original_owners: frozenset[Cell]) -> tuple[DryStage, ...]:
    """Register a bounded lateral fringe without changing any signed request."""
    axis = 0 if start[0] != target[0] else 2
    across = 2 - axis
    # Each transverse owner column covers the same longitudinal strip and
    # four level body/floor rows. Allocate the existing action-wide row budget
    # symmetrically where possible, constrained by the exact signed keys.
    column_cost = 4 * (abs(target[axis] - start[axis]) + 3)
    if len(original_owners) != 3 * column_cost:
        raise NoDryRoute("frontier_scope_unavailable")
    width_limit = 4096 // column_cost
    minimum = max(min(key[across] for key in stage.query.keys) * 16 for stage in stages)
    maximum = min(max(key[across] for key in stage.query.keys) * 16 + 15 for stage in stages)
    low, high = start[across] - 1, start[across] + 1
    while high - low + 1 < width_limit:
        previous = low, high
        if low > minimum:
            low -= 1
        if high - low + 1 < width_limit and high < maximum:
            high += 1
        if previous == (low, high):
            break
    if (low, high) == (start[across] - 1, start[across] + 1):
        return stages
    expanded = []
    for stage in stages:
        base = stage.query
        owners = frozenset((*pos[:across], coord, *pos[across + 1:])
                           for pos in base.owners for coord in range(low, high + 1))
        query = SectionQuery(owners)
        if query.keys != base.keys or not base.owners <= owners:
            raise NoDryRoute("frontier_scope_unavailable")
        a, b = stage.start, stage.end
        bounds = (low + 1, min(a[2], b[2]), high - 1, max(a[2], b[2])) if across == 0 else (
            min(a[0], b[0]), low + 1, max(a[0], b[0]), high - 1)
        expanded.append(DryStage(a, b, query, base.owners, bounds))
    if sum(len(stage.query.owners) for stage in expanded) > 4096:
        raise NoDryRoute("frontier_scope_unavailable")
    return tuple(expanded)


def _axial_stages(start: Cell, target: Cell, original_owners: frozenset[Cell]) -> tuple[DryStage, ...]:
    """Port the recovered axial windows, with all scopes fixed before reading."""
    axis = 0 if start[0] != target[0] else 2
    step = 1 if target[axis] > start[axis] else -1
    group = start[axis] >> 4
    # Include the opening's halo and, if it fits, one adjacent signed stripe.
    if (start[axis] - step) >> 4 == group:
        group += step
    cursor = start
    stages = []
    watched_keys = set()
    watched_owners = set()
    while cursor != target:
        edge = group * 16 + (14 if step > 0 else 1)
        coord = min(edge, target[axis]) if step > 0 else max(edge, target[axis])
        if (coord - cursor[axis]) * step <= 0:
            raise NoDryRoute("frontier_scope_unavailable")
        end = (*start[:axis], coord, *start[axis + 1:])
        required = standing_box(cursor, end).owners
        if stages:
            owners = frozenset(pos for pos in required if signed_section(pos) not in watched_keys)
            if any(signed_section(pos)[axis] != group for pos in owners):
                raise NoDryRoute("frontier_scope_unavailable")
        else:
            owners = required
        if not required <= watched_owners | owners or not owners <= original_owners:
            raise NoDryRoute("frontier_scope_unavailable")
        query = SectionQuery(owners)
        if not watched_keys.isdisjoint(query.keys):
            raise NoDryRoute("frontier_scope_unavailable")
        watched_keys.update(query.keys)
        watched_owners.update(owners)
        stages.append(DryStage(cursor, end, query))
        cursor, group = end, group + step
    if len(stages) < 2 or watched_owners != original_owners:
        raise NoDryRoute("frontier_scope_unavailable")
    return _widen_axial_stages(tuple(stages), start, target, original_owners)


def _reserve_axial_opening(stages: tuple[DryStage, ...]) -> tuple[DryStage, ...]:
    """Optionally register a small complete backing scope before the first cut."""
    first = stages[0]
    if first.fringe_bounds is None:
        return stages
    roles = standing_box(first.start, first.start)
    floors = frozenset(pos for pos in roles.owners - roles.support - roles.body
                       if pos[1] == first.start[1] - 1)
    remaining = min(16, 4096 - sum(len(stage.query.owners) for stage in stages))
    try:
        extra = reserve_sand_descendants(first.query.owners, floors, global_remaining=remaining)
    except UnprovedSand:
        return stages
    if not extra:
        return stages
    query = SectionQuery(first.query.owners | extra)
    if query.keys != first.query.keys:
        return stages
    return (replace(first, query=query, backing_extra=extra), *stages[1:])


def _cold_frontier_route(rows: Rows, start: Cell, goal: Cell, cold: SectionQuery) -> DryRoute:
    """Reuse the original proof of a clear prefix before an exact cold stripe."""
    dx, dz = goal[0] - start[0], goal[2] - start[2]
    if bool(dx) == bool(dz) or any(signed_section(pos) in cold.keys for pos in rows):
        raise NoDryRoute("frontier_scope_unavailable")
    step = (dx > 0) - (dx < 0), 0, (dz > 0) - (dz < 0)
    path = [start]
    for _ in range(abs(dx) + abs(dz)):
        previous = path[-1]
        following = tuple(a + b for a, b in zip(previous, step, strict=True))
        roles = standing_box(previous, following)
        missing = roles.owners - rows.keys()
        if not missing:
            if fit_standing(previous, following, rows) is not TerrainFit.CLEAR:
                raise NoDryRoute("frontier_geometry_unproven")
            path.append(following)
            continue
        if len(path) < 2 or not missing <= cold.owners:
            raise NoDryRoute("frontier_geometry_unproven")
        # Unknown cells must be exclusively in the next exact stripe; a
        # known obstruction at the frontier never authorizes the prefix.
        present = roles.owners - missing
        if fit_roles(TerrainRoles(present, roles.support & present, roles.body & present),
                     rows) is not TerrainFit.CLEAR:
            raise NoDryRoute("frontier_geometry_unproven")
        return DryRoute(tuple(path))
    raise NoDryRoute("frontier_scope_unavailable")


@dataclass(frozen=True, slots=True)
class BackingRead:
    query: SectionQuery
    known: frozenset[Cell]
    frame_count: int


@dataclass(frozen=True, slots=True)
class SandPathRead(BackingRead):
    cells: tuple[Cell, ...]


@dataclass(frozen=True, slots=True)
class LowerRead(BackingRead):
    height: int


@dataclass(frozen=True, slots=True)
class UpperRead(BackingRead):
    height: int


class NeedSupplementalRead(NoDryRoute):
    """An observation-only proposal; never a partially compiled path."""

    reason = "supplemental_read_required"

    def __init__(self, read: BackingRead):
        super().__init__(self.reason)
        self.read = read


class NeedSandBacking(NeedSupplementalRead):
    reason = "sand_backing_read_required"


class NeedLowerHeight(NeedSupplementalRead):
    reason = "lower_height_read_required"


class NeedUpperHeight(NeedSupplementalRead):
    reason = "upper_height_read_required"


def dry_opening_cell(ready: XYZ, look: tuple[float, float]) -> Cell:
    """The existing centered opening model, without any ground claim."""
    if not all(map(isfinite, ready)):
        raise NoDryRoute("unsupported original dry opening")
    x, eye, z = ready
    start = floor(x), round(eye - 1.62), floor(z)
    if (not -62 <= start[1] <= 317 or (x, z) != (start[0] + .5, start[2] + .5)
            or abs(eye - 1.62 - start[1]) > 2**-14):
        raise NoDryRoute("original_stance_unavailable")
    opening_reverse(look)
    return start


@dataclass(frozen=True, slots=True)
class DryActionPlan:
    start: Cell
    target: Cell
    ready: XYZ
    look: tuple[float,float]
    bounds: GroundBounds
    query: SectionQuery
    height_bounds: tuple[int, int] | None = None
    stages: tuple[DryStage, ...] = ()
    base_owners: frozenset[Cell] | None = None
    sand_extra: frozenset[Cell] | None = None
    lower_discovery: bool = False
    corridor_query: SectionQuery | None = None
    near_goal: NearXZGoal | None = None
    extended_upper: int | None = None

    @property
    def incumbent_query(self) -> SectionQuery:
        fringe = self.query.opening_fringe
        return SectionQuery(self.query.owners - fringe) if fringe else self.query

    @property
    def ordinary_owners(self) -> frozenset[Cell]:
        return self.query.owners - self.query.opening_fringe - (self.sand_extra or frozenset())

    @property
    def read_stages(self) -> tuple[DryStage, ...]:
        base = self.base_owners
        if base is None and (self.sand_extra or self.query.opening_fringe):
            base = self.ordinary_owners
        if self.corridor_query is not None:
            # Register the potential side halo before the first request, but
            # do not change legacy base/search/predicted-placement authority.
            return (DryStage(self.start,self.target,self.corridor_query,base or self.ordinary_owners),)
        return self.stages or (DryStage(self.start, self.target, self.query, base),)

    @classmethod
    def from_opening(cls, ready: XYZ, look: tuple[float,float], goal: XZGoal | FootGoal | NearXZGoal) -> "DryActionPlan":
        if type(goal) not in (XZGoal, FootGoal, NearXZGoal):
            raise NoDryRoute("unsupported original dry opening")
        start = dry_opening_cell(ready, look)
        target = goal.position if type(goal) is FootGoal else (goal.position[0], start[1], goal.position[1])
        if type(goal) is NearXZGoal and goal._contains_column(start[::2]):
            raise NoDryRoute("near_goal_stance_unobserved")
        if target[::2] == start[::2]:
            raise NoDryRoute("outside_terrain_window")
        dy = target[1] - start[1]
        if abs(dy) > 2 or not -63 <= target[1] <= 317:
            raise NoDryRoute("unsupported_goal_height")
        bounds = min(start[0], target[0]), min(start[2], target[2]), max(start[0], target[0]), max(start[2], target[2])

        def plane(y):
            return standing_box((start[0], y, start[2]), (target[0], y, target[2])).owners

        # The original XZ and exact adjacent-height queries keep their
        # signed corridor. Additional height planes cannot introduce a
        # new section beyond the flat/first-unit read.
        y = start[1]
        owners = plane(y)
        if type(goal) is NearXZGoal:
            # The center defines only the original local read rectangle.
            # The area goal remains the endpoint predicate. Keep the original
            # read scope and flat proof. Declare complete ordinary height
            # bands only within the same signed group and owner budget.
            try:
                query = SectionQuery(owners)
            except ValueError:
                if (start[0] == target[0]) == (start[2] == target[2]):
                    raise
                stages = _axial_stages(start, target, owners)
                return cls(start, target, ready, look, bounds, stages[0].query,
                           stages=stages, near_goal=goal)
            floors = frozenset(pos for pos in owners if pos[1] == y - 1)
            query, sand_extra = _reserve_floor_backing(query, floors)
            # Lower bands already fit within the reserved owners. Classify
            # them before reading, not from the contents of a backing row.
            level = owners
            lower = y
            for height in (y - 1, y - 2):
                if height < -63 or not (band := plane(height)) <= query.owners:
                    break
                level |= band
                lower = height
            upper = y
            if y < 317:
                rise = plane(y + 1)
                keys = set(query.keys)
                if (len(query.owners | rise) <= 4096
                        and all(signed_section(pos) in keys for pos in rise - query.owners)):
                    query = SectionQuery(query.owners | rise)
                    level |= rise
                    upper = y + 1
            # A higher landing is optional. Keep the original height band
            # intact and reserve complete extra planes without a new section.
            extended_upper = None
            if upper > y:
                limit = min(317, y + _MAX_PROGRAM_FRAMES - _OPENING_NEUTRALS)
                expanded_owners = query.owners
                for height in range(upper + 1, limit + 1):
                    rise = plane(height)
                    extra = rise - expanded_owners
                    if len(expanded_owners) + len(extra) > 4096 or any(
                            signed_section(pos) not in keys for pos in extra):
                        break
                    expanded_owners |= rise
                    level |= rise
                    extended_upper = height
                if extended_upper is not None:
                    query = SectionQuery(expanded_owners)
            query = _reserve_near_fringe(query, start, goal, floors,
                                          adjacent_backing=lower != y or upper != y or sand_extra is not None)
            # A full possible gravity chain may exceed the owner budget
            # even when complete ordinary lower planes fit. Keep the base,
            # original +1 and existing fringe, exchanging only optional
            # highest planes when the new lower plane needs space.
            if sand_extra is None:
                keys = set(query.keys)
                for height in (y - 1, y - 2):
                    if height < -63:
                        break
                    band = plane(height)
                    if any(signed_section(pos) not in keys for pos in band):
                        break
                    widened = query.owners | band
                    highest = extended_upper
                    while len(widened) > 4096 and highest is not None:
                        widened -= plane(highest) - plane(highest - 1)
                        highest = highest - 1 if highest > upper + 1 else None
                    if len(widened) > 4096:
                        break
                    query = SectionQuery(widened, opening_fringe=query.opening_fringe)
                    level = (level | band) & widened
                    lower = height
                    extended_upper = highest
            if lower != y or upper != y:
                sand_extra = query.owners-level-query.opening_fringe
                return cls(start, target, ready, look, bounds, query, height_bounds=(lower,upper),
                           base_owners=owners, sand_extra=sand_extra, near_goal=goal,
                           extended_upper=extended_upper)
            return cls(start, target, ready, look, bounds, query, near_goal=goal, sand_extra=sand_extra)
        height_bounds = None
        if dy:
            step = 1 if dy > 0 else -1
            owners |= plane(y + step)
            if abs(dy) == 2:
                extra = plane(target[1])
                if not {signed_section(p) for p in extra} <= {signed_section(p) for p in owners}:
                    raise NoDryRoute("unsupported_goal_height_scope")
                owners |= extra
                height_bounds = min(y, target[1]), max(y, target[1])
        elif type(goal) is FootGoal:
            # Exact equal-height goals may require a short up/down detour.
            # Register the complete additional owner rows before any read.
            keys = {signed_section(p) for p in owners}
            optional = {height: plane(height) for height in (y - 1, y + 1)
                        if -63 <= height <= 317}
            available = {height: area for height, area in optional.items()
                         if {signed_section(p) for p in area} <= keys}
            widened = owners.union(*available.values())
            if available and len(widened) <= 4096:
                owners = widened
                height_bounds = min(y, *available), max(y, *available)
        try:
            query = SectionQuery(owners)
        except ValueError:
            if type(goal) is not XZGoal or (start[0] == target[0]) == (start[2] == target[2]):
                raise
            stages = _reserve_axial_opening(_axial_stages(start, target, owners))
            return cls(start, target, ready, look, bounds, stages[0].query, None, stages)
        base_owners = None
        if type(goal) is XZGoal:
            base = query.owners
            keys = set(query.keys)
            for height in (y - 1, y + 1, y - 2, y + 2):
                if not -63 <= height <= 317:
                    continue
                step = 1 if height > y else -1
                band = frozenset().union(*(plane(h) for h in range(y, height + step, step)))
                if {signed_section(pos) for pos in band} <= keys and len(owners | band) <= 4096:
                    owners |= band
            if owners != base:
                base_owners = base
                query = SectionQuery(owners)
        sand_extra = None
        if not dy:
            # Reserve every potential floor/low-halo column in the
            # original same-height corridor, but no new signed key.
            floors = frozenset(pos for pos in plane(y) if pos[1] == y - 1)
            query, sand_extra = _reserve_floor_backing(query, floors)
        alternate = None
        if type(goal) is XZGoal and not dy:
            owners = corridor_owners(start,target,query.owners,query.keys)
            if owners:
                alternate = SectionQuery(query.owners | owners)
        return cls(start, target, ready, look, bounds, query, height_bounds,
                   base_owners=base_owners, sand_extra=sand_extra,
                   lower_discovery=type(goal) is XZGoal, corridor_query=alternate)

    def _height_owners(self, height: int):
        y = self.start[1]
        return frozenset().union(*(standing_box((self.start[0], h, self.start[2]),
                                               (self.target[0], h, self.target[2])).owners
                                  for h in range(min(y, height), max(y, height) + 1)))

    def single_dependencies(self, route: DryRoute | LevelCorridorRoute | OpenPassageRiseRoute) -> frozenset[Cell]:
        if type(route) in (LevelCorridorRoute, OpenPassageRiseRoute):
            return route.dependencies
        if self.query.opening_fringe:
            needed = _route_owners(route)
            if needed & self.query.opening_fringe:
                return needed | route.sand_dependencies
        if self.base_owners is None and not self.lower_discovery:
            return route.sand_dependencies
        low = min(cell[1] for cell in route.cells)
        high = max(cell[1] for cell in route.cells)
        if low == high == self.start[1]:
            return route.sand_dependencies
        return self._height_owners(low) | self._height_owners(high) | route.sand_dependencies

    def compile(self, protocol: Protocol, reply: RawPacket, *, max_frames: int=160,
                dirty: frozenset[Cell] = frozenset(),
                work_budget: DryWorkBudget | None = None, allow_adjacent_backing: bool = False,
                allow_flat_reverse: bool = False
                ) -> tuple[DryRoute,tuple[DryFrame,...]]:
        """Decode exactly the one expected reply and predict a neutral-ended program.

        The raw reply's identity, freshness and invalidation are session concerns;
        neither this method nor a program is evidence of actual arrival.
        """
        if self.stages:
            raise NoDryRoute("staged_route_needs_current_stage")
        original = self.incumbent_query
        ordinary = original if not self.sand_extra else SectionQuery(self.ordinary_owners)
        base = ordinary if self.base_owners is None else SectionQuery(self.base_owners)
        rows = base.decode(protocol, reply)
        budget = work_budget if work_budget is not None else DryWorkBudget()
        if self.near_goal is not None:
            fringe = self.query.opening_fringe
            fringe_dirty = dirty & fringe
            dirty -= fringe
            if dirty - (original.owners - base.owners):
                raise NoDryRoute("geometry_unproven")
            y = self.start[1]
            incumbent = ordinary
            if self.extended_upper is not None:
                upper_roles = frozenset(pos for pos in ordinary.owners if pos[1] > y + 3)
                incumbent = SectionQuery(ordinary.owners - upper_roles)
                incumbent_dirty = dirty - upper_roles
            else:
                incumbent_dirty = dirty
            finish = finish_near_frontier(rows, self.near_goal, self.start, self.ready, self.look,
                                         terminal=None, forward_history=(), budget=budget,
                                         max_frames=max_frames, allow_calibrated_crossing=not incumbent_dirty)
            rise_extra = frozenset(pos for pos in ordinary.owners if pos[1] >= y + 3)
            backing_scope = original.owners - rise_extra
            sand_in_base = any(pos[1] == y - 1 and row[0] == _SAND for pos, row in rows.items())
            sand = backing_scope != base.owners and sand_in_base
            gravel = any(pos[1] == self.start[1] - 1 and row[0] == _GRAVEL
                         for pos, row in rows.items())
            if finish is None and not (dirty & backing_scope) and (sand or gravel):
                expanded = SectionQuery(backing_scope).decode(protocol, reply)
                finish = finish_near_frontier(expanded, self.near_goal, self.start, self.ready, self.look,
                                             terminal=None, forward_history=(), budget=budget,
                                             max_frames=max_frames, sand_registered=backing_scope,
                                             allow_gravel_halo=gravel)
                if finish is None and sand and allow_adjacent_backing:
                    read = self._adjacent_backing(expanded, max_frames=max_frames, charge=budget.spend)
                    if read is not None:
                        raise NeedSandBacking(read)
            if finish is None and self.height_bounds is not None:
                # Keep the incumbent descent choices ahead of a higher
                # finish. Neither fallback may borrow optional backing rows.
                expanded = incumbent.decode(protocol, reply)
                lower, upper = self.height_bounds
                heights = (*range(y - 1, lower - 1, -1), *range(y + 1, upper + 1))
                for height in heights:
                    needed = self._height_owners(height)
                    if not needed <= expanded.keys() or needed & dirty:
                        continue
                    view = {pos: expanded[pos] for pos in needed}
                    finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, goal_height=height)
                    if finish is not None:
                        break
                if finish is None and lower < y:
                    # A same-height finish may cross one shallow valley using
                    # only the ordinary band already registered above.
                    needed = self._height_owners(y - 1)
                    if needed <= expanded.keys() and not needed & dirty:
                        view = {pos: expanded[pos] for pos in needed}
                        finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                     terminal=None, forward_history=(), budget=budget,
                                                     max_frames=max_frames, shallow_valley=True)
                if finish is None and budget.remaining and lower < upper and ordinary.keys == original.keys:
                    # Endpoint height and the ordinary motion band are independent.
                    # All roles must come from the original clean ordinary query.
                    needed = self._height_owners(lower) | self._height_owners(upper)
                    if needed <= ordinary.owners & expanded.keys() and not needed & dirty:
                        view = {pos: expanded[pos] for pos in needed}
                        for height in (y, *heights):
                            finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                         terminal=None, forward_history=(), budget=budget,
                                                         max_frames=max_frames, goal_height=height,
                                                         ordinary_height_band=self.height_bounds)
                            if finish is not None:
                                break
            if (finish is None and self.extended_upper is not None and budget.remaining
                    and type(max_frames) is int and max_frames > _OPENING_NEUTRALS + 1):
                expanded = ordinary.decode(protocol, reply)
                upper = min(self.extended_upper, y + max_frames - _OPENING_NEUTRALS)
                for height in range(y + 2, upper + 1):
                    needed = self._height_owners(height)
                    if not needed <= expanded.keys() or needed & dirty:
                        break
                    view = {pos: expanded[pos] for pos in needed}
                    finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, goal_height=height,
                                                 ordinary_height_band=(y, height), allow_settled_rise=True)
                    if finish is not None:
                        break
            if (finish is None and self.height_bounds is not None and self.height_bounds[1] > y
                    and budget.remaining):
                needed = self._height_owners(y + 1)
                if needed <= incumbent.owners & expanded.keys() and not needed & dirty:
                    view = {pos: expanded[pos] for pos in needed}
                    finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, goal_height=y + 1,
                                                 allow_centered_rise=True)
            if (finish is None and self.extended_upper is not None and budget.remaining
                    and type(max_frames) is int and max_frames > _OPENING_NEUTRALS + 1):
                # The centered opening can compose with subsequent already
                # proved same-heading rises. Keep the same complete bands
                # and consume only the remaining original work budget.
                for height in range(y + 2, upper + 1):
                    needed = self._height_owners(height)
                    if not needed <= expanded.keys() or needed & dirty:
                        break
                    view = {pos: expanded[pos] for pos in needed}
                    finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, goal_height=height,
                                                 ordinary_height_band=(y, height), allow_centered_rise=True)
                    if finish is not None:
                        break
            if (finish is None and fringe and not fringe_dirty and not (dirty & base.owners)
                    and budget.remaining):
                # All original choices took priority. Admit only a complete
                # ordinary level view of the same signed receipt. No new
                # height band, backing proof, or calibrated crossing.
                scope = base.owners | fringe
                view = SectionQuery(scope).decode(protocol, reply)
                if view.keys() == scope:
                    candidate = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                   terminal=None, forward_history=(), budget=budget,
                                                   max_frames=max_frames)
                    if (candidate is not None and candidate.dependencies & fringe
                            and candidate.dependencies <= scope):
                        finish = candidate
            if (finish is None and self.height_bounds is not None and self.height_bounds[1] > y
                    and budget.remaining and self.look == (0., 0.)):
                # Ordinary centered and all other original candidates take
                # priority; a first right-angle launch uses the same clean band.
                needed = self._height_owners(y + 1)
                if needed <= incumbent.owners & expanded.keys() and not needed & dirty:
                    view = {pos: expanded[pos] for pos in needed}
                    x, _, z = self.start
                    if any(fit_rise(self.start, (x + dx, y + 1, z), view) is TerrainFit.CLEAR
                           for dx in (-1, 1)):
                        finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                     terminal=None, forward_history=(), budget=budget,
                                                     max_frames=max_frames, goal_height=y + 1,
                                                     allow_centered_rise=True, turn_opening_rise=True)
            if (finish is None and self.height_bounds is not None and self.height_bounds[0] <= y - 2
                    and budget.remaining):
                needed = self._height_owners(y - 2)
                if needed <= incumbent.owners and not needed & dirty:
                    view = incumbent.decode(protocol, reply)
                    if needed <= view.keys():
                        finish = finish_near_frontier({pos: view[pos] for pos in needed}, self.near_goal,
                                                     self.start, self.ready, self.look, terminal=None,
                                                     forward_history=(), budget=budget, max_frames=max_frames,
                                                     goal_height=y - 2, direct_drop=True)
            if finish is None:
                if (allow_adjacent_backing and self.extended_upper is not None
                        and not dirty and not fringe_dirty and budget.remaining):
                    read = self._adjacent_upper(self.query.decode(protocol, reply),
                                                max_frames=max_frames, charge=budget.spend)
                    if read is not None:
                        raise NeedUpperHeight(read)
                if allow_flat_reverse and not dirty and not fringe_dirty and budget.remaining:
                    # Original finishes and supplemental reads took priority.
                    # Reuse the same clean, observed base and ordinary flat motion.
                    finish = finish_near_frontier(rows, self.near_goal, self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, flat_reverse_only=True)
                    if (finish is None and budget.remaining
                            and complete_cluster_departure(self.start, opening_reverse(self.look)[::2], rows) is not None):
                        finish = finish_near_frontier(rows, self.near_goal, self.start, self.ready, self.look,
                                                     terminal=None, forward_history=(), budget=budget,
                                                     max_frames=max_frames, flat_reverse_only=True,
                                                     allow_departure_cluster=True)
                        if finish is None and fringe and budget.remaining:
                            scope = base.owners | fringe
                            view = SectionQuery(scope).decode(protocol, reply)
                            if view.keys() == scope:
                                candidate = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                                               terminal=None, forward_history=(), budget=budget,
                                                               max_frames=max_frames, flat_reverse_only=True,
                                                               allow_departure_cluster=True)
                                if (candidate is not None and candidate.dependencies & fringe
                                        and candidate.dependencies <= scope):
                                    finish = candidate
                if (finish is None and allow_flat_reverse and not dirty and not fringe_dirty
                        and budget.remaining and self.look == (0., 0.) and self.height_bounds is not None
                        and self.height_bounds[0] < y):
                    # Same original clean ordinary band; no new read or continuation.
                    needed = self._height_owners(y - 1)
                    if needed <= incumbent.owners:
                        view = incumbent.decode(protocol, reply)
                        if needed <= view.keys():
                            finish = finish_near_frontier({pos: view[pos] for pos in needed}, self.near_goal,
                                                         self.start, self.ready, self.look,
                                                         terminal=None, forward_history=(), budget=budget,
                                                         max_frames=max_frames, goal_height=y - 1,
                                                         reverse_drop_only=True)
                if (finish is None and allow_adjacent_backing and sand_in_base
                        and (not sand or (self.start[0] != self.target[0] and self.start[2] != self.target[2]))
                        and not dirty and not fringe_dirty and budget.remaining):
                    # A floor at the bottom of its signed section has no
                    # in-section backing reservation. A turning route likewise
                    # gets an observation-only candidate only after every
                    # original proved choice has failed.
                    read = self._adjacent_backing(original.decode(protocol, reply),
                                                 max_frames=max_frames, charge=budget.spend, work_budget=budget)
                    if read is not None:
                        raise NeedSandBacking(read)
                if (finish is None and allow_adjacent_backing and not dirty and not fringe_dirty
                        and budget.remaining):
                    read = self._adjacent_lower(self.query.decode(protocol, reply),
                                                 max_frames=max_frames, charge=budget.spend)
                    if read is not None:
                        raise NeedLowerHeight(read)
                if (finish is None and not dirty and not fringe_dirty and budget.remaining
                        and self.near_goal.radius == 0 and self.look == (0., 0.)
                        and self.target == (self.start[0], y, self.start[2] + 1)
                        and self.height_bounds is not None and self.height_bounds[1] > y):
                    # Existing backed support, existing centered rise, and
                    # only the same clean original receipt. Ordinary choices
                    # retain priority; no supplemental read is requested.
                    target = self.target[0], y + 1, self.target[2]
                    view = original.decode(protocol, reply)
                    if (self._height_owners(y + 1) <= view.keys()
                            and any(view[p][0] == _SAND for p in rise_envelope(self.start, target).support)):
                        finish = finish_frontier(view, target[::2], self.start, self.ready, self.look,
                                                 terminal=None, forward_history=(), budget=budget,
                                                 max_frames=max_frames, _same_height=True,
                                                 sand_registered=original.owners, goal_height=y + 1,
                                                 allow_centered_rise=True)
                if (finish is None and allow_flat_reverse and not dirty and not fringe_dirty
                        and budget.remaining and self.near_goal.radius == 0 and self.look == (0.,0.)
                        and self.target == (self.start[0],y,self.start[2]-1)
                        and self.height_bounds is not None and self.height_bounds[1] > y):
                    # Same original centered rise and normal neutral turn,
                    # only for the complete adjacent ordinary upper stance.
                    needed = self._height_owners(y + 1)
                    if needed <= incumbent.owners:
                        view = incumbent.decode(protocol,reply)
                        target = self.target[0],y+1,self.target[2]
                        if needed <= view.keys():
                            finish = finish_frontier({pos:view[pos] for pos in needed},target[::2],
                                                     self.start,self.ready,self.look,terminal=None,
                                                     forward_history=(),budget=budget,max_frames=max_frames,
                                                     _same_height=True,goal_height=y+1,
                                                     allow_centered_rise=True,reverse_rise_only=True)
                if finish is None:
                    raise NoDryRoute("geometry_unproven")
            return finish.route, finish.frames
        refusal = None
        attempts = 0

        def try_goal(view, target, band, limit, *, sand_registered=None, flat_reverse_only=False):
            nonlocal attempts, refusal
            try:
                routes = dry_route_candidates(view, self.start, target, self.bounds,
                                              excluded_heading=opening_reverse(self.look),
                                              height_bounds=band, work_budget=budget,
                                              sand_registered=sand_registered, flat_reverse_only=flat_reverse_only,
                                              allow_grass_feet=(not flat_reverse_only and band is None
                                                                and target[1] == self.start[1]
                                                                and sand_registered is None and not dirty),
                                              allow_calibrated_opening=self.look == (0., 0.))
                for route in islice(routes, limit):
                    attempts += 1
                    try:
                        if sand_registered is not None:
                            # Re-prove only the selected sweep's exact
                            # backing chains, never all explored branches.
                            dependencies = sand_route_dependencies(route.cells, view, registered=sand_registered)
                            if not dependencies:
                                continue
                            route = replace(route, sand_dependencies=dependencies)
                        return route, compile_dry_motion(route, self.ready, self.look, max_frames=max_frames,
                                                         allow_flat_reverse=flat_reverse_only)
                    except NoDryMotion as error:
                        if refusal is None:
                            refusal = error
            except NoDryRoute as error:
                if str(error) == "planning_budget":
                    raise
                if refusal is None:
                    refusal = error
            return None

        result = try_goal(rows, self.target, self.height_bounds, 2)
        if result is not None:
            return result
        if self.base_owners is not None:
            expanded = ordinary.decode(protocol, reply)
            y = self.start[1]
            for h in (y - 1, y + 1, y - 2, y + 2):
                if attempts >= 3:
                    break
                if not -63 <= h <= 317:
                    continue
                needed = self._height_owners(h)
                if not needed <= expanded.keys() or needed & dirty:
                    continue
                target = self.target[0], h, self.target[2]
                view = {pos: expanded[pos] for pos in needed}
                if fit_standing(target, target, view) is not TerrainFit.CLEAR:
                    continue
                result = try_goal(view, target, (min(y, h), max(y, h)), min(2, 3 - attempts))
                if result is not None:
                    return result
        # Only a geometry failure with actual ordinary sand in the
        # original floor band opens the same-height sand fallback.
        if (self.sand_extra is not None and attempts == 0
                and any(pos[1] == self.start[1] - 1 and row[0] == _SAND
                        for pos, row in rows.items())):
            expanded = self.query.decode(protocol, reply)
            clean = {pos: row for pos, row in expanded.items() if pos not in dirty}
            result = try_goal(clean, self.target, None, 2, sand_registered=self.query.owners)
            if result is not None:
                return result
            if allow_adjacent_backing and attempts == 0:
                read = self._adjacent_backing(clean, max_frames=max_frames, charge=budget.spend)
                if read is not None:
                    raise NeedSandBacking(read)
        if (allow_adjacent_backing and self.lower_discovery and attempts == 0
                and not dirty and str(refusal) in ("geometry_unproven", "goal_stance_blocked_in_window")):
            # A different height is not a landing claim. Only the observed,
            # incomplete lower endpoint permits a bounded adjacent observation.
            expanded = self.query.decode(protocol, reply)
            read = self._adjacent_lower(expanded, max_frames=max_frames, charge=budget.spend)
            if read is not None:
                raise NeedLowerHeight(read)
        # Reuse the original ordinary rows and share the search budget
        # with earlier attempts; no extra read or reverse height change.
        if allow_flat_reverse and attempts == 0 and not dirty and self.start[1] == self.target[1]:
            result = try_goal(rows, self.target, None, 2, flat_reverse_only=True)
            if result is not None:
                return result
        failure = refusal or NoDryRoute("ordinary_plan_unavailable")
        if (isinstance(failure, NoDryRoute) and self.lower_discovery
                and self.base_owners is not None and attempts < 3):
            # The session may try the last same-height band only after its
            # existing optional corridor fails. Keep the original attempt cap.
            failure.composed_level_attempts = 3 - attempts
        raise failure

    def compile_phase_fallback(self, protocol, reply, *, max_frames, dirty, work_budget):
        """Last local phase candidate after all incumbent session alternatives."""
        y = self.start[1]
        if (self.stages or self.near_goal is None or dirty or not work_budget.remaining
                or self.look != (0.,0.) or self.target[0] != self.start[0]
                or self.target[2] >= self.start[2] or self.height_bounds is None
                or self.height_bounds[1] <= y):
            raise NoDryRoute("geometry_unproven")
        original = self.incumbent_query
        view = original.decode(protocol,reply)
        first = self.start[0],y+1,self.start[2]-1
        if (self._height_owners(y + 1) <= view.keys()
                and fit_rise(self.start,first,view) is TerrainFit.UNKNOWN):
            context = ExperimentalPhaseContext(view,original.owners,work_budget.spend)
            if context.rise(self.start,first) is TerrainFit.CLEAR:
                finish = finish_near_frontier(view,self.near_goal,self.start,self.ready,self.look,
                                              terminal=None,forward_history=(),budget=work_budget,max_frames=max_frames,
                                              goal_height=y,ordinary_height_band=(y,y+1),
                                              allow_centered_rise=True,phase_context=context)
                if finish is not None:
                    return finish.route,finish.frames
        raise NoDryRoute("geometry_unproven")

    def compile_composed_level(self, protocol, reply, *, max_frames, dirty, work_budget,
                               max_attempts):
        """Try the same XZ stance through an already registered unit-height band."""
        if (not self.lower_discovery or self.base_owners is None or self.stages
                or self.near_goal is not None or self.target[1] != self.start[1]
                or type(max_attempts) is not int or not 1 <= max_attempts <= 3):
            raise NoDryRoute("composed_level_unproved")
        ordinary = self.query if not self.sand_extra else SectionQuery(self.ordinary_owners)
        rows = ordinary.decode(protocol, reply)
        y = self.start[1]
        needed = self._height_owners(y)
        if (not needed <= rows.keys() or needed & dirty
                or fit_standing(self.target, self.target, rows) is not TerrainFit.CLEAR):
            raise NoDryRoute("composed_level_unproved")
        heights = [y]
        for height in (y - 1, y + 1):
            if not -63 <= height <= 317:
                continue
            band = self._height_owners(height)
            if band <= rows.keys() and not band & dirty:
                heights.append(height)
                needed |= band
        if len(heights) == 1:
            raise NoDryRoute("composed_level_unproved")
        view = {pos: rows[pos] for pos in needed}
        routes = dry_route_candidates(view, self.start, self.target, self.bounds,
                                      excluded_heading=opening_reverse(self.look),
                                      height_bounds=(min(heights), max(heights)), work_budget=work_budget)
        refusal = None
        for route in islice(routes, min(2, max_attempts)):
            if all(cell[1] == y for cell in route.cells):
                continue
            try:
                return route, compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
            except NoDryMotion as error:
                refusal = refusal or error
        raise refusal or NoDryRoute("composed_level_unproved")

    def compile_open_corridor(self, protocol, reply, *, max_frames, dirty, work_budget, rise=False):
        """A fallback candidate only from the original, pre-registered cut."""
        query=self.corridor_query
        if query is None or query.keys!=self.query.keys or self.stages or dirty:
            raise NoDryRoute("level_corridor_unproved")
        rows=query.decode_explicit_dry(protocol,reply)
        compile_passage = compile_open_passage_rise if rise else compile_corridor
        return compile_passage(self.start,self.target,self.ready,self.look,rows,
                               max_frames=max_frames,work_budget=work_budget)

    def _adjacent_lower(self, rows: Rows, *, max_frames: int, charge=None) -> BackingRead | None:
        # Observation only: the old exact XZ unit descent, or a Near
        # second descent with its entire intermediate band already read.
        # Do not re-read a key or use an unknown partial stance.
        y = self.start[1]
        near = self.near_goal is not None
        if (not (self.lower_discovery or near) or self.stages or self.target[1] != y
                or y <= -63 or not self.query.owners <= rows.keys()
                or fit_standing(self.start, self.start, rows) is not TerrainFit.CLEAR
                or fit_standing(self.target, self.target, rows) is TerrainFit.CLEAR):
            return None
        if near and not self._height_owners(y - 1) <= self.query.owners:
            # A missing first lower band cannot distinguish an ordinary
            # descent from a deeper unobserved valley. Keep that boundary.
            return None
        height = y - (2 if near else 1)
        if height < -63:
            return None
        return self._adjacent_lower_at(rows, height, max_frames=max_frames, charge=charge)

    def _adjacent_lower_at(self, rows: Rows, height: int, *, max_frames: int, charge=None):
        target = self.target[0], height, self.target[2]
        band = self._height_owners(height)
        missing = band - self.query.owners
        oldkeys = set(self.query.keys)
        if not missing or any(signed_section(p) in oldkeys for p in missing):
            return None
        newkeys = {signed_section(p) for p in missing}
        if any((x, h + 1, z) not in oldkeys for x, h, z in newkeys):
            return None
        if len(self.query.owners | missing) > 4096 or section_group(self.query.owners | missing) is None:
            return None
        roles = standing_box(target, target)
        present = roles.owners & self.query.owners
        absent = roles.owners - present
        if (not roles.support & absent or not absent <= missing
                or not present or fit_roles(TerrainRoles(present, roles.support & present,
                                                       roles.body & present), rows) is not TerrainFit.CLEAR):
            return None
        try:
            query = SectionQuery(frozenset(missing))
        except ValueError:
            return None
        if charge is not None:
            for _ in roles.owners:
                charge()
        # Every horizontal cardinal cell requires at least one input in
        # this modeled stock lane (per-frame displacement < one cell),
        # plus its four fixed opening neutrals. This is a lower bound,
        # not a hypothetical executable path or an ETA.
        bound = 4 + abs(target[0] - self.start[0]) + abs(target[2] - self.start[2])
        if bound > max_frames:
            raise NoDryMotion("input_budget")
        known = frozenset(band & self.query.owners)
        return (LowerRead(query, known, bound, height) if self.near_goal is not None
                else BackingRead(query, known, bound))

    def _adjacent_upper(self, rows: Rows, *, max_frames: int, charge=None) -> UpperRead | None:
        # Discover one complete ordinary height band only after the original
        # regional choices failed. An already observed full floor and clear
        # partial stance justify observation, never movement.
        y = self.start[1]
        if self.extended_upper is None:
            return None
        height = self.extended_upper + 1
        if (self.near_goal is None or self.stages or not y + 2 < height <= 317
                or not self.query.owners <= rows.keys()
                or fit_standing(self.start, self.start, rows) is not TerrainFit.CLEAR):
            return None
        # Preserve the incumbent fully observed body choice first.
        read = self._adjacent_upper_at(rows, height, max_frames=max_frames, charge=charge)
        if read is not None:
            return read
        # A more elevated candidate must be indicated by existing ordinary
        # support and an explicitly observed air feet cell. A missing head
        # can justify a new passive view, never a partial movement proof.
        ordinary = self.ordinary_owners
        try:
            states = _dry_states()
        except ValueError:
            return None
        candidates = set()
        for x,h,z in ordinary:
            if (not height < h <= 317 or not self.near_goal._contains_column((x,z))
                    or (x,h+1,z) in self.query.owners or (x,h-1,z) not in ordinary):
                continue
            if charge is not None:
                charge()
            support = frozenset({(x,h-1,z)})
            if (_dry_primary(rows.get((x,h,z)), states) == states.air
                    and fit_roles(TerrainRoles(support,support,frozenset()), rows) is TerrainFit.CLEAR):
                candidates.add(h)
        for h in sorted(candidates):
            read = self._adjacent_upper_at(rows, h, max_frames=max_frames, charge=charge,
                                           missing_head=True)
            if read is not None:
                return read
        return None

    def _adjacent_upper_at(self, rows: Rows, height: int, *, max_frames: int,
                           charge=None, missing_head=False) -> UpperRead | None:
        band = self._height_owners(height)
        missing = band - self.query.owners
        oldkeys = set(self.query.keys)
        if (not missing or any(signed_section(pos) in oldkeys for pos in missing)
                or any((x, h-1, z) not in oldkeys for x,h,z in map(signed_section, missing))
                or len(self.query.owners | missing) > 4096
                or section_group(self.query.owners | missing) is None):
            return None
        known = band - missing
        if missing_head and not known <= self.ordinary_owners:
            return None
        missing_keys = frozenset(map(signed_section, missing)) if missing_head else frozenset()
        # Only columns with a complete observed floor and known clear body
        # may justify a missing upper owner. The requested region is intact.
        columns = sorted({(x,z) for x,h,z in known if h == height-1
                          and self.near_goal._contains_column((x,z))},
                         key=lambda col: (abs(col[0]-self.start[0])+abs(col[1]-self.start[2]), col))
        for x,z in columns:
            roles = standing_box((x,height,z), (x,height,z))
            absent = roles.owners - known
            present = roles.owners & known
            if charge is not None:
                for _ in present:
                    charge()
            if not absent or not absent <= missing or not roles.support <= present:
                continue
            if missing_head:
                states = _dry_states()
                # A partially known target must itself justify every new
                # signed section in the complete ordinary height band.
                if ((x,height,z) not in present or (x,height+1,z) not in absent
                        or _dry_primary(rows.get((x,height,z)), states) != states.air
                        or frozenset(map(signed_section, absent)) != missing_keys):
                    continue
            elif not roles.body <= present:
                continue
            if fit_roles(TerrainRoles(present, roles.support, roles.body & present), rows) is not TerrainFit.CLEAR:
                continue
            # Only an eligible target can justify inspecting the complete
            # retained band. Charge and reprove that scope exactly as before.
            if charge is not None:
                for _ in known:
                    charge()
            if fit_roles(TerrainRoles(known, frozenset(), frozenset()), rows) is not TerrainFit.CLEAR:
                return None
            bound = _OPENING_NEUTRALS + abs(x-self.start[0])+abs(z-self.start[2])
            if bound > max_frames:
                raise NoDryMotion("input_budget")
            return UpperRead(SectionQuery(frozenset(missing)), known, bound, height)
        return None

    def compile_upper(self, protocol: Protocol, first: RawPacket, read: UpperRead,
                      reply: RawPacket, *, max_frames: int, dirty: frozenset[Cell],
                      work_budget: DryWorkBudget) -> tuple[DryRoute, tuple[DryFrame, ...], Rows]:
        """Reprove the ordinary higher region from two disjoint current receipts."""
        initial = self.query.decode(protocol, first)
        if (type(read) is not UpperRead or dirty
                or self._adjacent_upper(initial, max_frames=max_frames, charge=work_budget.spend) != read):
            raise NoDryRoute("upper_height_unproved")
        further = read.query.decode(protocol, reply)
        height = read.height
        band = self._height_owners(height)
        if not self.query.owners.isdisjoint(read.query.owners) or not band <= initial.keys() | further.keys():
            raise NoDryRoute("upper_height_unproved")
        view = {pos: row for pos, row in (initial | further).items() if pos in band}
        finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                     terminal=None, forward_history=(), budget=work_budget,
                                     max_frames=max_frames, goal_height=height,
                                     ordinary_height_band=(self.start[1], height), allow_settled_rise=True)
        if finish is None:
            raise NoDryRoute("upper_height_unproved")
        return finish.route, finish.frames, view

    def compile_lower(self, protocol: Protocol, first: RawPacket, read: BackingRead,
                      reply: RawPacket, *, max_frames: int, dirty: frozenset[Cell],
                      work_budget: DryWorkBudget) -> tuple[DryRoute, tuple[DryFrame, ...], Rows]:
        """Prove the selected lower endpoint from both current receipts."""
        initial = self.query.decode(protocol, first)
        if dirty or self._adjacent_lower(initial, max_frames=max_frames,
                                         charge=work_budget.spend) != read:
            raise NoDryRoute("lower_height_unproved")
        further = read.query.decode(protocol, reply)
        height = read.height if type(read) is LowerRead else self.start[1] - 1
        band = self._height_owners(height)
        if not self.query.owners.isdisjoint(read.query.owners) or not band <= initial.keys() | further.keys():
            raise NoDryRoute("lower_height_unproved")
        view = {pos: row for pos, row in (initial | further).items() if pos in band}
        target = self.target[0], height, self.target[2]
        if type(read) is LowerRead:
            # Use the same exact regional finish and ordinary calibrated
            # descent compiler; do not choose a different pre-read center.
            if self.near_goal is None or not self.near_goal._contains_column(target[::2]):
                raise NoDryRoute("lower_height_unproved")
            finish = finish_frontier(view, target[::2], self.start, self.ready, self.look,
                                     terminal=None, forward_history=(), budget=work_budget,
                                     max_frames=max_frames, _same_height=True, goal_height=height)
            if finish is None:
                raise NoDryRoute("lower_height_unproved")
            return finish.route, finish.frames, view
        routes = dry_route_candidates(view, self.start, target, self.bounds,
                                      excluded_heading=opening_reverse(self.look),
                                      height_bounds=(target[1], self.start[1]), work_budget=work_budget)
        refusal = None
        for route in islice(routes, 2):
            try:
                frames = compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
                return route, frames, view
            except NoDryMotion as error:
                refusal = error
        raise refusal or NoDryRoute("lower_height_unproved")


    def _adjacent_backing(self, rows: Rows, *, max_frames: int, charge=None,
                          work_budget: DryWorkBudget | None = None) -> BackingRead | None:
        # A single straight same-height corridor has a complete, bounded
        # necessary sweep. No unproved detour or vertical movement may
        # solicit another packet.
        dx = self.target[0] - self.start[0]
        dz = self.target[2] - self.start[2]
        direction = (dx > 0) - (dx < 0), 0, (dz > 0) - (dz < 0)
        if self.stages or self.sand_extra is None or self.start[1] != self.target[1]:
            return None
        if dx and dz and self.near_goal is not None and work_budget is not None:
            return self._adjacent_path(rows, max_frames=max_frames, work_budget=work_budget)
        if bool(dx) == bool(dz) or direction == opening_reverse(self.look):
            return None
        pending = adjacent_sand_need(standing_box(self.start, self.target), rows,
                                     registered=self.incumbent_query.owners, charge=charge)
        if pending is None:
            return None
        try:
            query = SectionQuery(pending.owners)
        except ValueError:
            return None
        if not set(query.keys).isdisjoint(self.query.keys):
            return None
        # A nominal tape's length is a pure budget preflight. Discard
        # it; no geometry or input authority follows from this estimate.
        direct = DryRoute(tuple(tuple(a + i * b for a, b in zip(self.start, direction, strict=True))
                                for i in range(abs(dx) + abs(dz) + 1)))
        count = len(compile_dry_motion(direct, self.ready, self.look, max_frames=max_frames))
        return BackingRead(query, pending.known, count)

    def _adjacent_path(self, rows: Rows, *, max_frames: int, work_budget: DryWorkBudget):
        # One ordinary same-height candidate in the original rectangle.
        # A pending edge informs only the passive query, never movement.
        registered = self.incumbent_query.owners
        if self.near_goal is None or not rows.keys() <= registered:
            return None
        scope = AdjacentSandObservation(rows, registered, work_budget.spend)
        try:
            candidate = next(dry_route_candidates(rows, self.start, self.target, self.bounds,
                excluded_heading=opening_reverse(self.look), work_budget=work_budget, _observation=scope), None)
        except NoDryRoute as error:
            if str(error) == "planning_budget":
                raise
            return None
        if type(candidate) is not PendingSandRoute or not self.near_goal._contains_column(candidate.cells[-1][::2]):
            return None
        try:
            query = SectionQuery(candidate.need.owners)
        except ValueError:
            return None
        if not set(query.keys).isdisjoint(self.query.keys):
            return None
        # Same existing neutral-ended budget preflight; discard all nominal frames.
        count = len(compile_dry_motion(DryRoute(candidate.cells), self.ready, self.look, max_frames=max_frames))
        return SandPathRead(query, candidate.need.known, count, candidate.cells)

    def compile_backed(self, protocol: Protocol, first: RawPacket, read: BackingRead,
                       reply: RawPacket, *, max_frames: int, dirty: frozenset[Cell],
                       work_budget: DryWorkBudget
                       ) -> tuple[DryRoute, tuple[DryFrame, ...], Rows]:
        """Re-prove the original same-height goal from two actual receipts."""
        original = self.incumbent_query
        initial = original.decode(protocol, first)
        dirty -= self.query.opening_fringe
        clean = {pos: row for pos, row in initial.items() if pos not in dirty}
        if type(read) is SandPathRead:
            cells = read.cells
            if (self.near_goal is None or len(cells) < 2 or cells[0] != self.start
                    or not self.near_goal._contains_column(cells[-1][::2])):
                raise NoDryRoute("sand_backing_unproved")
            # Reprove only the selected original path/prefix, not a new search.
            scope = AdjacentSandObservation(clean, original.owners, work_budget.spend)
            pending = scope.request(cells)
            if pending is None or pending.owners != read.query.owners or pending.known != read.known:
                raise NoDryRoute("sand_backing_unproved")
        elif self._adjacent_backing(clean, max_frames=max_frames, charge=work_budget.spend) != read:
            raise NoDryRoute("sand_backing_unproved")
        further = read.query.decode(protocol, reply)
        registered = original.owners | read.query.owners
        if (not self.query.owners.isdisjoint(read.query.owners)
                or len(self.query.owners | read.query.owners) > 4096):
            raise NoDryRoute("sand_registration_unavailable")
        clean.update({pos: row for pos, row in further.items() if pos not in dirty})
        if type(read) is SandPathRead:
            # New actual receipt: no eligibility cache survives. Prove every
            # selected edge and its entire dependency chain before compiling.
            deps = set()
            for a, b in pairwise(read.cells):
                work_budget.spend()
                roles = standing_box(a, b)
                try:
                    proof = prove_sand_backing(roles, clean, registered=registered)
                except UnprovedSand as error:
                    raise NoDryRoute("sand_backing_unproved") from error
                if fit_standing(a, b, clean, sand_registered=registered) is not TerrainFit.CLEAR:
                    raise NoDryRoute("sand_backing_unproved")
                deps.update(roles.owners | proof.dependencies)
            route = DryRoute(read.cells, sand_dependencies=frozenset(deps))
            frames = compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
            if len(frames) != read.frame_count:
                raise NoDryMotion("sand_backing_program_changed")
            return route, frames, clean
        roles = standing_box(self.start, self.target)
        try:
            proof = prove_sand_backing(roles, clean, registered=registered)
        except UnprovedSand as error:
            raise NoDryRoute("sand_backing_unproved") from error
        if fit_standing(self.start, self.target, clean, sand_registered=registered) is not TerrainFit.CLEAR:
            raise NoDryRoute("sand_backing_unproved")
        refusal = None
        routes = dry_route_candidates(clean, self.start, self.target, self.bounds,
                                      excluded_heading=opening_reverse(self.look),
                                      work_budget=work_budget, sand_registered=registered)
        for route in islice(routes, 2):
            try:
                # This is a straight corridor; the complete sweep proof
                # contains all of the actual route's backing dependencies.
                route = replace(route, sand_dependencies=proof.dependencies)
                frames = compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
                if len(frames) != read.frame_count:
                    raise NoDryMotion("sand_backing_program_changed")
                return route, frames, clean
            except NoDryMotion as error:
                refusal = error
        raise refusal or NoDryRoute("sand_backing_unproved")

    def _frontier_roles(self, index: int) -> TerrainRoles:
        end = self.stages[index].end
        dx, dz = self.target[0] - end[0], self.target[2] - end[2]
        following = end[0] + (dx > 0) - (dx < 0), end[1], end[2] + (dz > 0) - (dz < 0)
        return standing_box(end, following)

    def _prove_frontier(self, rows: Rows, index: int) -> None:
        roles = self._frontier_roles(index)
        cold = self.stages[index + 1].query
        missing = roles.owners - rows.keys()
        if not missing or not missing <= cold.owners:
            raise NoDryRoute("frontier_geometry_unproven")
        present = roles.owners - missing
        if fit_roles(TerrainRoles(present, roles.support & present, roles.body & present),
                     rows) is not TerrainFit.CLEAR:
            raise NoDryRoute("frontier_geometry_unproven")

    def stage_dependencies(self, index: int, route: DryRoute) -> frozenset[Cell]:
        """Promote only actual level sweep owners and the known frontier roles."""
        stage = self.stages[index]
        if (len(route.cells) < 2 or route.cells[0] != stage.start or route.cells[-1] != stage.end
                or any(cell[1] != stage.start[1] for cell in route.cells)):
            raise NoDryRoute("frontier_geometry_unproven")
        owners = set()
        for a, b in zip(route.cells, route.cells[1:]):
            if abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1:
                raise NoDryRoute("frontier_geometry_unproven")
            owners.update(standing_box(a, b).owners)
        if index + 1 < len(self.stages):
            owners.update(self._frontier_roles(index).owners - self.stages[index + 1].query.owners)
        return frozenset(owners)

    def compile_near_stage(self, rows: Rows, index: int, terminal: DryFrame | None,
                           forward_history: tuple[float, ...], *, max_frames: int,
                           work_budget: DryWorkBudget,
                           expand_rows: Callable[[], Rows]) -> LocalFinish | None:
        """Try a final region column using only this stage's observed level view."""
        goal = self.near_goal
        if goal is None:
            return None
        if not self.stages or not 0 <= index < len(self.stages) or (index == 0) != (terminal is None):
            raise NoDryRoute("frontier_handoff_unavailable")
        stage = self.stages[index]
        a, b = stage.start, stage.end
        x0, z0, x1, z1 = stage.fringe_bounds or (
            min(a[0], b[0]), min(a[2], b[2]), max(a[0], b[0]), max(a[2], b[2]))
        center = goal.position
        nearest = max(x0, min(center[0], x1)), max(z0, min(center[1], z1))
        if not goal._contains_column(nearest):
            return None
        registered = frozenset(pos for prior in self.stages[:index + 1] for pos in prior.query.owners)
        if not rows.keys() <= registered:
            raise NoDryRoute("frontier_scope_unavailable")
        owners = standing_box((x0, a[1], z0), (x1, a[1], z1)).owners

        def finish(view):
            local = {pos: row for pos, row in view.items() if pos in owners}
            return finish_near_frontier(local, goal, a, self.ready, self.look, terminal=terminal,
                                        forward_history=forward_history, budget=work_budget,
                                        max_frames=max_frames)

        candidate = finish(rows)
        if candidate is not None or stage.fringe_bounds is None:
            return candidate
        # Decode only the immutable fringe of cuts that have already arrived.
        expanded = expand_rows()
        if (not expanded.keys() <= registered or not rows.keys() <= expanded.keys()
                or any(expanded[pos] != value for pos, value in rows.items())):
            raise NoDryRoute("frontier_scope_unavailable")
        return finish(expanded)

    def compile_stage(self, rows: Rows, index: int, terminal: DryFrame | None,
                      forward_history: tuple[float, ...], *, max_frames: int,
                      work_budget: DryWorkBudget | None = None,
                      expand_rows: Callable[[], Rows] | None = None) -> tuple[DryRoute, tuple[DryFrame, ...]]:
        """Try the original corridor first; detour only within registered dry rows."""
        if not self.stages or not 0 <= index < len(self.stages) or (index == 0) != (terminal is None):
            raise NoDryRoute("frontier_handoff_unavailable")
        stage = self.stages[index]
        registered = frozenset(pos for prior in self.stages[:index + 1] for pos in prior.query.owners)
        if not rows.keys() <= registered:
            raise NoDryRoute("frontier_scope_unavailable")
        look = self.look if terminal is None else terminal.look
        a, b = stage.start, stage.end
        bounds = min(a[0], b[0]), min(a[2], b[2]), max(a[0], b[0]), max(a[2], b[2])
        budget = work_budget if work_budget is not None else DryWorkBudget()

        def searched(search_bounds):
            return dry_route_candidates(rows, a, b, search_bounds,
                                        excluded_heading=opening_reverse(look), work_budget=budget)

        def compile_candidates(routes):
            refusal = None
            for route in islice(routes, 2):
                try:
                    frames = (compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
                              if terminal is None else compile_dry_resume(
                                  route, terminal, max_frames=max_frames, forward_history=forward_history))
                    if not self.stage_dependencies(index, route) <= rows.keys():
                        raise NoDryRoute("frontier_geometry_unproven")
                    return route, frames
                except NoDryMotion as error:
                    if refusal is None:
                        refusal = error
            if refusal is not None:
                raise refusal
            raise NoDryRoute("frontier_geometry_unproven")

        try:
            if index + 1 < len(self.stages):
                route = _cold_frontier_route(rows, a, self.target, self.stages[index + 1].query)
                if route.cells[-1] != b:
                    raise NoDryRoute("frontier_geometry_unproven")
                return compile_candidates((route,))
            return compile_candidates(searched(bounds))
        except NoDryRoute as error:
            if stage.fringe_bounds is None or str(error) == "planning_budget":
                raise
        # No new query or vertical route: only existing signed proof may
        # widen a search to an exact same-plane axial frontier or final goal.
        if expand_rows is not None:
            expanded = expand_rows()
            if (not expanded.keys() <= registered or not rows.keys() <= expanded.keys()
                    or any(expanded[pos] != value for pos, value in rows.items())):
                raise NoDryRoute("frontier_scope_unavailable")
            rows = expanded
        if index + 1 < len(self.stages):
            self._prove_frontier(rows, index)
        return compile_candidates(searched(stage.fringe_bounds))
