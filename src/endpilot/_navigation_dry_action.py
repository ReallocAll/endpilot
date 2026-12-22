"""Build one exact dry action without granting session authority.

The session must authorize a current original opening and signed terrain receipt,
watch the entire read scope, and submit frames through its one owned input driver.
"""

from dataclasses import dataclass
from itertools import islice
from math import floor, isfinite

from ._navigation_motion import DryFrame, NoDryMotion, XYZ, compile_dry_motion, opening_reverse
from ._navigation_plan import DryRoute, GroundBounds, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from ._navigation_terrain import Cell, signed_section, standing_box
from .navigation import FootGoal, XZGoal
from .protocol import Protocol, RawPacket


@dataclass(frozen=True, slots=True)
class DryActionPlan:
    start: Cell
    target: Cell
    ready: XYZ
    look: tuple[float,float]
    bounds: GroundBounds
    query: SectionQuery
    height_bounds: tuple[int, int] | None = None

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
        return cls(start, target, ready, look, bounds, SectionQuery(owners), height_bounds)

    def compile(self, protocol: Protocol, reply: RawPacket, *, max_frames: int=160
                ) -> tuple[DryRoute,tuple[DryFrame,...]]:
        """Decode exactly the one expected reply and predict a neutral-ended program.

        The raw reply's identity, freshness and invalidation are session concerns;
        neither this method nor a program is evidence of actual arrival.
        """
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
