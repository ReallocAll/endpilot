"""Build one exact dry action without granting session authority.

The session must authorize a current original opening and signed terrain receipt,
watch the entire read scope, and submit frames through its one owned input driver.
"""

from dataclasses import dataclass
from itertools import islice
from math import floor, isfinite

from ._navigation_motion import DryFrame, NoDryMotion, XYZ, compile_dry_motion, compile_dry_resume, opening_reverse
from ._navigation_plan import DryRoute, GroundBounds, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, fit_roles, fit_standing, signed_section, standing_box
from .navigation import FootGoal, XZGoal
from .protocol import Protocol, RawPacket


@dataclass(frozen=True, slots=True)
class DryStage:
    start: Cell
    end: Cell
    query: SectionQuery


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
    return tuple(stages)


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
class DryActionPlan:
    start: Cell
    target: Cell
    ready: XYZ
    look: tuple[float,float]
    bounds: GroundBounds
    query: SectionQuery
    height_bounds: tuple[int, int] | None = None
    stages: tuple[DryStage, ...] = ()

    @property
    def read_stages(self) -> tuple[DryStage, ...]:
        return self.stages or (DryStage(self.start, self.target, self.query),)

    @classmethod
    def from_opening(cls, ready: XYZ, look: tuple[float,float], goal: XZGoal | FootGoal) -> "DryActionPlan":
        if type(goal) not in (XZGoal, FootGoal) or not all(map(isfinite,ready)):
            raise NoDryRoute("unsupported original dry opening")
        x,eye,z=ready
        start=floor(x),round(eye-1.62),floor(z)
        if (not -62<=start[1]<=317 or (x,z)!=(start[0]+.5,start[2]+.5)
                or abs(eye-1.62-start[1])>2**-14):
            raise NoDryRoute("original_stance_unavailable")
        opening_reverse(look)
        target = goal.position if type(goal) is FootGoal else (goal.position[0], start[1], goal.position[1])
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
            stages = _axial_stages(start, target, owners)
            return cls(start, target, ready, look, bounds, stages[0].query, None, stages)
        return cls(start, target, ready, look, bounds, query, height_bounds)

    def compile(self, protocol: Protocol, reply: RawPacket, *, max_frames: int=160
                ) -> tuple[DryRoute,tuple[DryFrame,...]]:
        """Decode exactly the one expected reply and predict a neutral-ended program.

        The raw reply's identity, freshness and invalidation are session concerns;
        neither this method nor a program is evidence of actual arrival.
        """
        if self.stages:
            raise NoDryRoute("staged_route_needs_current_stage")
        rows=self.query.decode(protocol,reply)
        routes=dry_route_candidates(rows,self.start,self.target,self.bounds,
                                    excluded_heading=opening_reverse(self.look),
                                    height_bounds=self.height_bounds)
        refusal=None
        for route in islice(routes,2):
            try:
                return route,compile_dry_motion(route,self.ready,self.look,max_frames=max_frames)
            except NoDryMotion as error:
                if refusal is None:
                    refusal=error
        if refusal is not None:
            raise refusal
        raise NoDryRoute("ordinary_plan_unavailable")


    def compile_stage(self, rows: Rows, index: int, terminal: DryFrame | None,
                      forward_history: tuple[float, ...], *, max_frames: int) -> tuple[DryRoute, tuple[DryFrame, ...]]:
        """Compile a stage only from owners of its registered read prefix."""
        if not self.stages or not 0 <= index < len(self.stages) or (index == 0) != (terminal is None):
            raise NoDryRoute("frontier_handoff_unavailable")
        stage = self.stages[index]
        registered = frozenset(pos for prior in self.stages[:index + 1] for pos in prior.query.owners)
        if not rows.keys() <= registered:
            raise NoDryRoute("frontier_scope_unavailable")
        look = self.look if terminal is None else terminal.look
        if index + 1 < len(self.stages):
            route = _cold_frontier_route(rows, stage.start, self.target, self.stages[index + 1].query)
            if route.cells[-1] != stage.end:
                raise NoDryRoute("frontier_geometry_unproven")
            routes = (route,)
        else:
            a, b = stage.start, stage.end
            bounds = min(a[0], b[0]), min(a[2], b[2]), max(a[0], b[0]), max(a[2], b[2])
            routes = dry_route_candidates(rows, a, b, bounds, excluded_heading=opening_reverse(look))
        refusal = None
        for route in islice(routes, 2):
            try:
                frames = (compile_dry_motion(route, self.ready, self.look, max_frames=max_frames)
                          if terminal is None else compile_dry_resume(
                              route, terminal, max_frames=max_frames, forward_history=forward_history))
                return route, frames
            except NoDryMotion as error:
                if refusal is None:
                    refusal = error
        if refusal is not None:
            raise refusal
        raise NoDryRoute("frontier_geometry_unproven")
