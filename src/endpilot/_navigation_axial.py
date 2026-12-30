"""Continuous axial frontiers with disjoint signed section groups."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import islice

from ._navigation_terrain import (
    UnprovedSand, Cell, Rows, TerrainFit, TerrainRoles, fit_roles, fit_standing, signed_section,
    standing_box,
)
from ._navigation_sand import reserve_sand_descendants
from ._navigation_frontier import LocalFinish, finish_near_frontier
from ._navigation_motion import (
    DryFrame, NoDryMotion, XYZ, compile_dry_motion, compile_dry_resume, opening_reverse,
)
from ._navigation_plan import DryRoute, DryWorkBudget, GroundBounds, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from .navigation import NearXZGoal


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


def axial_stages(start: Cell, target: Cell, original_owners: frozenset[Cell]) -> tuple[DryStage, ...]:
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


def reserve_axial_opening(stages: tuple[DryStage, ...]) -> tuple[DryStage, ...]:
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
class AxialPlan:
    target: Cell
    ready: XYZ
    look: tuple[float, float]
    stages: tuple[DryStage, ...]
    near_goal: NearXZGoal | None = None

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
                      work_budget: DryWorkBudget,
                      expand_rows: Callable[[], Rows]) -> tuple[DryRoute, tuple[DryFrame, ...]]:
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
        budget = work_budget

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
        expanded = expand_rows()
        if (not expanded.keys() <= registered or not rows.keys() <= expanded.keys()
                or any(expanded[pos] != value for pos, value in rows.items())):
            raise NoDryRoute("frontier_scope_unavailable")
        rows = expanded
        if index + 1 < len(self.stages):
            self._prove_frontier(rows, index)
        return compile_candidates(searched(stage.fringe_bounds))
