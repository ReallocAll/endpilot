"""Build one exact dry action without granting session authority.

The session must authorize a current original opening and signed terrain receipt,
watch required and promoted terrain owners, and submit frames through its one owned input driver.
"""

from dataclasses import dataclass, replace
from itertools import islice, pairwise
from math import floor, isfinite

from ._navigation_terrain import (
    _SAND, _GRAVEL, UnprovedSand, prove_sand_backing, Cell, Rows, TerrainFit, TerrainRoles, _dry_primary,
    _dry_states, fit_roles, fit_rise, fit_standing, section_group, signed_section, standing_box, standing_owners,
    rise_envelope, complete_cluster_departure,
)
from ._navigation_sand import (
    AdjacentSandObservation, adjacent_sand_need, reserve_sand_descendants, sand_route_dependencies,
)
from ._navigation_corridor import (
    LevelCorridorRoute, OpenPassageRiseRoute, compile_corridor, compile_open_passage_rise, corridor_owners,
)
from ._navigation_frontier import finish_frontier, finish_near_frontier, _route_owners
from ._navigation_motion import (
    DryFrame, NoDryMotion, XYZ, _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS, compile_dry_motion,
    opening_reverse,
)
from ._navigation_plan import (DryLaunch, DryRoute, DryWorkBudget, GroundBounds, NoDryRoute, PendingSandRoute,
                               dry_route_candidates)
from ._navigation_sections import SectionQuery
from .navigation import FootGoal, NearXZGoal, XZGoal
from .protocol import Protocol, RawPacket


from ._navigation_axial import AxialPlan, DryStage, axial_stages, reserve_axial_opening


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


@dataclass(frozen=True, slots=True)
class BackingRead:
    purpose = "sand_backing"
    query: SectionQuery
    known: frozenset[Cell]
    frame_count: int

    def dependencies(self, plan, route):
        return plan.single_dependencies(route)


@dataclass(frozen=True, slots=True)
class SandPathRead(BackingRead):
    cells: tuple[Cell, ...]


@dataclass(frozen=True, slots=True)
class LowerRead(BackingRead):
    purpose = "lower_height"
    height: int


@dataclass(frozen=True, slots=True)
class UpperRead(BackingRead):
    purpose = "upper_height"
    height: int

    def dependencies(self, plan, route):
        return plan.single_dependencies(route) | _route_owners(route)


class NeedSupplementalRead(NoDryRoute):
    """An observation-only proposal; never a partially compiled path."""

    def __init__(self, read: BackingRead):
        super().__init__(read.purpose + "_read_required")
        self.read = read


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
    goal: FootGoal | NearXZGoal | XZGoal
    ready: XYZ
    look: tuple[float,float]
    bounds: GroundBounds
    query: SectionQuery
    height_bounds: tuple[int, int] | None = None
    base_owners: frozenset[Cell] | None = None
    sand_extra: frozenset[Cell] | None = None
    corridor_query: SectionQuery | None = None
    extended_upper: int | None = None

    @property
    def target(self):
        return self.goal.position if isinstance(self.goal, FootGoal) else (
            self.goal.position[0], self.start[1], self.goal.position[1])

    @property
    def near_goal(self):
        return self.goal if isinstance(self.goal, NearXZGoal) else None

    @property
    def incumbent_query(self) -> SectionQuery:
        fringe = self.query.opening_fringe
        return SectionQuery(self.query.owners - fringe) if fringe else self.query

    @property
    def ordinary_owners(self) -> frozenset[Cell]:
        return self.query.owners - self.query.opening_fringe - (self.sand_extra or frozenset())

    @property
    def opening(self) -> DryStage:
        base = self.base_owners
        if base is None and (self.sand_extra or self.query.opening_fringe):
            base = self.ordinary_owners
        if self.corridor_query is not None:
            # Register the potential side halo before the first request, but
            # do not change legacy base/search/predicted-placement authority.
            return DryStage(self.start, self.target, self.corridor_query, base or self.ordinary_owners)
        return DryStage(self.start, self.target, self.query, base)

    @classmethod
    def from_opening(cls, ready: XYZ, look: tuple[float,float], goal: XZGoal | FootGoal | NearXZGoal) -> "DryActionPlan | AxialPlan":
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

        y = start[1]
        base = standing_box(start, (target[0], y, target[2])).owners
        height_bounds = None
        owners = base
        if dy:
            first = y + (1 if dy > 0 else -1)
            owners = standing_owners(bounds, min(first, y), max(first, y))
            if abs(dy) == 2:
                height_bounds = min(y, target[1]), max(y, target[1])
                wider = standing_owners(bounds, *height_bounds)
                if not set(map(signed_section, wider)) <= set(map(signed_section, owners)):
                    raise NoDryRoute("unsupported_goal_height_scope")
                owners = wider
        try:
            query = SectionQuery(owners)
        except ValueError:
            if type(goal) is FootGoal or (start[0] == target[0]) == (start[2] == target[2]):
                raise
            stages = axial_stages(start, target, owners)
            if type(goal) is NearXZGoal:
                return AxialPlan(target, ready, look, stages, goal)
            return AxialPlan(target, ready, look, reserve_axial_opening(stages))
        if dy:
            return cls(start, goal, ready, look, bounds, query, height_bounds)

        # The rectangle occupies the same signed X/Z keys on every row.
        # Four rows prove one standing plane. Each additional complete
        # height costs exactly one row, irrespective of the path through it.
        floors = frozenset(pos for pos in base if pos[1] == y - 1)
        room = 4096 // len(floors) - 4
        below = (y - 1) % 16
        above = 15 - (y + 2) % 16
        if type(goal) is NearXZGoal:
            return cls._near_opening(start, goal, ready, look, bounds, query, floors, room, below, above)

        base_owners = None
        if type(goal) is FootGoal:
            # An exact same-height detour needs the entire available band.
            down, up = min(1, below), min(1, above)
            if 0 < down + up <= room:
                height_bounds = y - down, y + up
                query = SectionQuery(standing_owners(bounds, *height_bounds))
        else:
            down = up = 0
            for distance in (1, 2):
                if distance <= below and down + up < room:
                    down = distance
                if distance <= above and down + up < room:
                    up = distance
            if down or up:
                base_owners = base
                query = SectionQuery(standing_owners(bounds, y - down, y + up))
        query, sand_extra = _reserve_floor_backing(query, floors)
        alternate = None
        if type(goal) is XZGoal:
            extra = corridor_owners(start, target, query.owners, query.keys)
            if extra:
                alternate = SectionQuery(query.owners | extra)
        return cls(start, goal, ready, look, bounds, query, height_bounds,
                   base_owners=base_owners, sand_extra=sand_extra, corridor_query=alternate)

    @classmethod
    def _near_opening(cls, start, goal, ready, look, bounds, base, floors, room, below, above):
        """Allocate complete rows before registering the optional lateral fringe."""
        y = start[1]
        # A gravity chain must reach the signed bottom or grant no sand proof.
        backing = below if below <= room else 0
        up = min(above, room - backing, _MAX_PROGRAM_FRAMES - _OPENING_NEUTRALS)
        owners = standing_owners(bounds, y - backing, y + up)
        query = _reserve_near_fringe(SectionQuery(owners), start, goal, floors,
                                     adjacent_backing=below <= room or up > 0)
        down = min(2, below)
        if below > room:
            # Keep the fringe and first rise. Lower landings take priority
            # over any remaining optional high rows.
            room = (4096 - len(query.opening_fringe)) // len(floors) - 4
            down = min(down, room - min(1, up))
            up = min(up, room - down)
            owners = standing_owners(bounds, y - down, y + up)
            query = SectionQuery(owners | query.opening_fringe, opening_fringe=query.opening_fringe)
        if not (down or up):
            return cls(start, goal, ready, look, bounds, query,
                       sand_extra=frozenset() if below <= room else None)
        return cls(start, goal, ready, look, bounds, query, (y - down, y + min(1, up)),
                   base_owners=base.owners, sand_extra=owners - standing_owners(bounds, y - down, y + up),
                   extended_upper=y + up if up > 1 else None)

    def _height_owners(self, height: int):
        y = self.start[1]
        return standing_owners(self.bounds, min(y, height), max(y, height))

    def single_dependencies(self, route: DryRoute | LevelCorridorRoute | OpenPassageRiseRoute) -> frozenset[Cell]:
        if type(route) in (LevelCorridorRoute, OpenPassageRiseRoute):
            return route.dependencies
        if self.query.opening_fringe:
            needed = _route_owners(route)
            if needed & self.query.opening_fringe:
                return needed | route.sand_dependencies
        if self.base_owners is None and not isinstance(self.goal, XZGoal):
            return route.sand_dependencies
        low = min(cell[1] for cell in route.cells)
        high = max(cell[1] for cell in route.cells)
        if low == high == self.start[1]:
            return route.sand_dependencies
        return self._height_owners(low) | self._height_owners(high) | route.sand_dependencies

    def _near_finishes(self, decode, base, ordinary, dirty, budget, max_frames):
        """Yield in proof priority order. Only a failed choice opens the next read."""
        original = self.incumbent_query
        rows = decode(base)
        x, y, z = self.start
        fringe = self.query.opening_fringe
        clean = not dirty
        clean_fringe = not dirty & fringe
        dirty = dirty - fringe
        if dirty - (original.owners - base.owners):
            raise NoDryRoute("geometry_unproven")
        upper_roles = (frozenset(p for p in ordinary.owners if p[1] > y + 3)
                       if self.extended_upper is not None else frozenset())
        incumbent = SectionQuery(ordinary.owners - upper_roles)

        def near(view, **options):
            return finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                        terminal=None, forward_history=(), budget=budget,
                                        max_frames=max_frames, **options)

        def project(needed, query=incumbent):
            if needed & dirty or not needed <= query.owners:
                return None
            source = decode(query)
            if needed <= source.keys():
                return {p: source[p] for p in needed}

        def fringe_finish(**options):
            if fringe and clean_fringe and budget.remaining:
                scope = base.owners | fringe
                view = decode(SectionQuery(scope))
                if view.keys() == scope:
                    result = near(view, **options)
                    if result is not None and result.dependencies & fringe and result.dependencies <= scope:
                        return result

        yield near(rows, allow_calibrated_crossing=not (dirty - upper_roles))
        backing = original.owners - frozenset(p for p in ordinary.owners if p[1] >= y + 3)
        floor = [row[0] for p, row in rows.items() if p[1] == y - 1]
        sand = backing != base.owners and _SAND in floor
        if not dirty & backing and (sand or _GRAVEL in floor):
            expanded = decode(SectionQuery(backing))
            yield near(expanded, sand_registered=backing, allow_gravel_halo=_GRAVEL in floor)
            if sand:
                read = self._adjacent_backing(expanded, max_frames=max_frames, charge=budget.spend)
                if read is not None:
                    raise NeedSupplementalRead(read)

        lower, upper = self.height_bounds or (y, y)
        if self.height_bounds is not None:
            decode(incumbent)
            heights = (*range(y - 1, lower - 1, -1), *range(y + 1, upper + 1))
            for h in heights:
                if (view := project(self._height_owners(h))) is not None:
                    yield near(view, goal_height=h)
            if lower < y and (view := project(self._height_owners(y - 1))) is not None:
                yield near(view, shallow_valley=True)
            if budget.remaining and lower < upper and ordinary.keys == original.keys:
                view = project(self._height_owners(lower) | self._height_owners(upper))
                if view is not None:
                    for h in (y, *heights):
                        yield near(view, goal_height=h, ordinary_height_band=self.height_bounds)

        # Settled extended rises precede centered single and extended rises.
        extended = (self.extended_upper is not None and type(max_frames) is int
                    and max_frames > _OPENING_NEUTRALS + 1)
        for centered in (False, True):
            if centered and upper > y and budget.remaining:
                if (view := project(self._height_owners(y + 1))) is not None:
                    yield near(view, goal_height=y + 1, launch=DryLaunch.CENTERED)
            if extended and budget.remaining:
                decode(ordinary)
                top = min(self.extended_upper, y + max_frames - _OPENING_NEUTRALS)
                for h in range(y + 2, top + 1):
                    view = project(self._height_owners(h), ordinary)
                    if view is None:
                        break
                    yield near(view, goal_height=h, ordinary_height_band=(y, h),
                               allow_settled_rise=not centered,
                               launch=DryLaunch.CENTERED if centered else DryLaunch.ORDINARY)

        yield fringe_finish()
        if upper > y and budget.remaining and self.look == (0., 0.):
            view = project(self._height_owners(y + 1))
            if view is not None and any(fit_rise(self.start, (x+dx, y+1, z), view) is TerrainFit.CLEAR
                                        for dx in (-1, 1)):
                yield near(view, goal_height=y + 1, launch=DryLaunch.TURN_RISE)
        if lower <= y - 2 and budget.remaining:
            if (view := project(self._height_owners(y - 2))) is not None:
                yield near(view, goal_height=y - 2, launch=DryLaunch.DIRECT_DROP)

        # Supplemental reads and reversed departures require the entire clean receipt.
        if not clean:
            return
        if self.extended_upper is not None and budget.remaining:
            read = self._adjacent_upper(decode(self.query), max_frames=max_frames, charge=budget.spend)
            if read is not None:
                raise NeedSupplementalRead(read)
        if budget.remaining:
            yield near(rows, launch=DryLaunch.REVERSE)
            if budget.remaining and complete_cluster_departure(self.start, opening_reverse(self.look)[::2], rows) is not None:
                yield near(rows, launch=DryLaunch.REVERSE_CLUSTER)
                yield fringe_finish(launch=DryLaunch.REVERSE_CLUSTER)
            if budget.remaining and self.look == (0., 0.) and lower < y:
                if (view := project(self._height_owners(y - 1))) is not None:
                    yield near(view, goal_height=y - 1, launch=DryLaunch.REVERSE_DROP)
        if budget.remaining:
            if _SAND in floor and (not sand or (x != self.target[0] and z != self.target[2])):
                read = self._adjacent_backing(decode(original), max_frames=max_frames,
                                              charge=budget.spend, work_budget=budget)
                if read is not None:
                    raise NeedSupplementalRead(read)
            if budget.remaining:
                read = self._adjacent_lower(decode(self.query), max_frames=max_frames, charge=budget.spend)
                if read is not None:
                    raise NeedSupplementalRead(read)

        if not (budget.remaining and self.near_goal.radius == 0 and self.look == (0., 0.) and upper > y):
            return
        needed = self._height_owners(y + 1)
        target = self.target[0], y + 1, self.target[2]
        if self.target == (x, y, z + 1):
            view = decode(original)
            if not needed <= view.keys() or not any(view[p][0] == _SAND for p in rise_envelope(self.start, target).support):
                return
            options = dict(sand_registered=original.owners, launch=DryLaunch.CENTERED)
        elif self.target == (x, y, z - 1):
            view = project(needed)
            if view is None:
                return
            options = dict(launch=DryLaunch.REVERSE_RISE)
        else:
            return
        yield finish_frontier(view, target[::2], self.start, self.ready, self.look,
                              terminal=None, forward_history=(), budget=budget, max_frames=max_frames,
                              _same_height=True, goal_height=y + 1, **options)

    def compile(self, protocol: Protocol, reply: RawPacket, *, max_frames: int,
                dirty: frozenset[Cell], work_budget: DryWorkBudget
                ) -> tuple[DryRoute,tuple[DryFrame,...]]:
        """Decode exactly the one expected reply and predict a neutral-ended program.

        The raw reply's identity, freshness and invalidation are session concerns;
        neither this method nor a program is evidence of actual arrival.
        """
        original = self.incumbent_query
        ordinary = original if not self.sand_extra else SectionQuery(self.ordinary_owners)
        base = ordinary if self.base_owners is None else SectionQuery(self.base_owners)
        budget = work_budget
        if self.near_goal is not None:
            # Keep projections local to this immutable reply and exact signed query.
            views = {}
            def decode(query):
                if query not in views:
                    views[query] = query.decode(protocol, reply)
                return views[query]

            for finish in self._near_finishes(decode, base, ordinary, dirty, budget, max_frames):
                if finish is not None:
                    return finish.route, finish.frames
            raise NoDryRoute("geometry_unproven")

        rows = base.decode(protocol, reply)
        refusal = None
        attempts = 0

        def try_goal(view, target, band, limit, *, sand_registered=None, launch=DryLaunch.ORDINARY):
            nonlocal attempts, refusal
            try:
                routes = dry_route_candidates(view, self.start, target, self.bounds,
                                              excluded_heading=opening_reverse(self.look),
                                              height_bounds=band, work_budget=budget,
                                              sand_registered=sand_registered, launch=launch,
                                              allow_grass_feet=(not launch.flat_reverse and band is None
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
                        return route, compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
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
            if attempts == 0:
                read = self._adjacent_backing(clean, max_frames=max_frames, charge=budget.spend)
                if read is not None:
                    raise NeedSupplementalRead(read)
        if (isinstance(self.goal, XZGoal) and attempts == 0
                and not dirty and str(refusal) in ("geometry_unproven", "goal_stance_blocked_in_window")):
            # A different height is not a landing claim. Only the observed,
            # incomplete lower endpoint permits a bounded adjacent observation.
            expanded = self.query.decode(protocol, reply)
            read = self._adjacent_lower(expanded, max_frames=max_frames, charge=budget.spend)
            if read is not None:
                raise NeedSupplementalRead(read)
        # Reuse the original ordinary rows and share the search budget
        # with earlier attempts; no extra read or reverse height change.
        if attempts == 0 and not dirty and self.start[1] == self.target[1]:
            result = try_goal(rows, self.target, None, 2, launch=DryLaunch.REVERSE)
            if result is not None:
                return result
        failure = refusal or NoDryRoute("ordinary_plan_unavailable")
        if (isinstance(failure, NoDryRoute) and isinstance(self.goal, XZGoal)
                and self.base_owners is not None and attempts < 3):
            # The session may try the last same-height band only after its
            # existing optional corridor fails. Keep the original attempt cap.
            failure.composed_level_attempts = 3 - attempts
        raise failure

    def compile_remaining(self, protocol, reply, refusal, *, max_frames, dirty, work_budget):
        """Continue the same single read after ordinary refusal, preserving its failure."""
        geometry = str(refusal) == "geometry_unproven"
        attempts = getattr(refusal, "composed_level_attempts", 0)

        def alternatives():
            if geometry and self.corridor_query is not None:
                yield self.compile_open_corridor, dirty, {}
            if attempts:
                yield self.compile_composed_level, dirty & self.query.owners, {"max_attempts": attempts}
            if (self.corridor_query is not None and work_budget.remaining
                    and (geometry or str(refusal) == "goal_stance_blocked_in_window")):
                yield self.compile_open_corridor, dirty, {"rise": True}

        for compile_route, excluded, options in alternatives():
            try:
                return compile_route(protocol, reply, max_frames=max_frames, dirty=excluded,
                                     work_budget=work_budget, **options)
            except NoDryRoute as failure:
                if str(failure) == "planning_budget":
                    break
            except ValueError:
                break
        raise refusal from None

    def compile_composed_level(self, protocol, reply, *, max_frames, dirty, work_budget,
                               max_attempts):
        """Try the same XZ stance through an already registered unit-height band."""
        if (not isinstance(self.goal, XZGoal) or self.base_owners is None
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
        if query is None or query.keys!=self.query.keys or dirty:
            raise NoDryRoute("level_corridor_unproved")
        rows=query.decode_explicit_dry(protocol,reply)
        compile_passage = compile_open_passage_rise if rise else compile_corridor
        return compile_passage(self.start,self.target,self.ready,self.look,rows,
                               max_frames=max_frames,work_budget=work_budget)

    def _adjacent_band(self, height):
        """Only disjoint, immediately adjacent signed sections may extend this cut."""
        band = self._height_owners(height)
        missing = band - self.query.owners
        new = frozenset(map(signed_section, missing))
        old = set(self.query.keys)
        step = 1 if height < self.start[1] else -1
        owners = self.query.owners | missing
        if (not new or not new.isdisjoint(old)
                or any((x, h + step, z) not in old for x, h, z in new)
                or len(owners) > 4096 or section_group(owners) is None):
            return None
        return band - missing, missing, new

    def _adjacent_lower(self, rows: Rows, *, max_frames: int, charge=None) -> LowerRead | None:
        # Observation only: the old exact XZ unit descent, or a Near
        # second descent with its entire intermediate band already read.
        # Do not re-read a key or use an unknown partial stance.
        y = self.start[1]
        near = self.near_goal is not None
        if (not (isinstance(self.goal, XZGoal) or near) or self.target[1] != y
                or y <= -63 or not self.query.owners <= rows.keys()
                or fit_standing(self.start, self.start, rows) is not TerrainFit.CLEAR
                or fit_standing(self.target, self.target, rows) is TerrainFit.CLEAR):
            return None
        if near and not self._height_owners(y - 1) <= self.query.owners:
            # A missing first lower band cannot distinguish an ordinary
            # descent from a deeper unobserved valley. Keep that boundary.
            return None
        height = y - (2 if near else 1)
        if height < -63 or (extension := self._adjacent_band(height)) is None:
            return None
        known, missing, _ = extension
        target = self.target[0], height, self.target[2]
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
        return LowerRead(query, known, bound, height)

    def _adjacent_upper(self, rows: Rows, *, max_frames: int, charge=None) -> UpperRead | None:
        # Discover one complete ordinary height band only after the original
        # regional choices failed. An already observed full floor and clear
        # partial stance justify observation, never movement.
        y = self.start[1]
        if self.extended_upper is None:
            return None
        height = self.extended_upper + 1
        if (self.near_goal is None or not y + 2 < height <= 317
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
        extension = self._adjacent_band(height)
        if extension is None:
            return None
        known, missing, missing_keys = extension
        if missing_head and not known <= self.ordinary_owners:
            return None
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

    def compile_supplemental(self, protocol, first, read, reply, *, max_frames, dirty, work_budget):
        """Reprove the same proposal against both current receipts before any input."""
        if not isinstance(read, (LowerRead, UpperRead)):
            return self.compile_backed(protocol, first, read, reply, max_frames=max_frames,
                                       dirty=dirty, work_budget=work_budget)
        initial = self.query.decode(protocol, first)
        failure = read.purpose + "_unproved"
        adjacent = self._adjacent_upper if type(read) is UpperRead else self._adjacent_lower
        if dirty or adjacent(initial, max_frames=max_frames, charge=work_budget.spend) != read:
            raise NoDryRoute(failure)
        further = read.query.decode(protocol, reply)
        height = read.height
        band = self._height_owners(height)
        if not self.query.owners.isdisjoint(read.query.owners) or not band <= initial.keys() | further.keys():
            raise NoDryRoute(failure)
        view = {pos: row for pos, row in (initial | further).items() if pos in band}
        target = self.target[0], height, self.target[2]
        if self.near_goal is not None:
            if type(read) is UpperRead:
                finish = finish_near_frontier(view, self.near_goal, self.start, self.ready, self.look,
                                             terminal=None, forward_history=(), budget=work_budget,
                                             max_frames=max_frames, goal_height=height,
                                             ordinary_height_band=(self.start[1], height), allow_settled_rise=True)
            else:
                if not self.near_goal._contains_column(target[::2]):
                    raise NoDryRoute(failure)
                finish = finish_frontier(view, target[::2], self.start, self.ready, self.look,
                                         terminal=None, forward_history=(), budget=work_budget,
                                         max_frames=max_frames, _same_height=True, goal_height=height)
            if finish is None:
                raise NoDryRoute(failure)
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
        if self.sand_extra is None or self.start[1] != self.target[1]:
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

        def prove(a, b):
            roles = standing_box(a, b)
            try:
                proof = prove_sand_backing(roles, clean, registered=registered)
            except UnprovedSand as error:
                raise NoDryRoute("sand_backing_unproved") from error
            if fit_standing(a, b, clean, sand_registered=registered) is not TerrainFit.CLEAR:
                raise NoDryRoute("sand_backing_unproved")
            return roles.owners, proof.dependencies

        if type(read) is SandPathRead:
            # Reprove every selected edge. The separate receipt grants no
            # authority to substitute a new path for the observed one.
            deps = set()
            for a, b in pairwise(read.cells):
                work_budget.spend()
                owners, backing = prove(a, b)
                deps.update(owners | backing)
            routes = (DryRoute(read.cells, sand_dependencies=frozenset(deps)),)
        else:
            _, dependencies = prove(self.start, self.target)
            candidates = dry_route_candidates(clean, self.start, self.target, self.bounds,
                                               excluded_heading=opening_reverse(self.look),
                                               work_budget=work_budget, sand_registered=registered)
            routes = (replace(route, sand_dependencies=dependencies) for route in islice(candidates, 2))
        refusal = None
        for route in routes:
            try:
                frames = compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
                if len(frames) != read.frame_count:
                    raise NoDryMotion("sand_backing_program_changed")
                return route, frames, clean
            except NoDryMotion as error:
                refusal = error
        raise refusal or NoDryRoute("sand_backing_unproved")
