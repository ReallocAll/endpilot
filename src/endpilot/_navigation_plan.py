"""Bounded route planning over one immutable dry terrain observation."""

from collections import deque
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, _dry_states, drop_phases, fit, rise_envelope, standing_box

type GroundBounds = tuple[int, int, int, int]
type HorizontalGoal = tuple[int, int]

_DIRECTIONS = ((0, 1), (1, 0), (0, -1), (-1, 0))


@dataclass(frozen=True, slots=True)
class DryRoute:
    cells: tuple[Cell, ...]
    # Set to 2 only when the planner has proved that runout for every drop.
    # None keeps the original single terminal drop contract.
    proved_drop_runout: int | None = None

    @property
    def spans(self) -> tuple[tuple[Cell, Cell], ...]:
        if len(self.cells)<2:
            return ()
        out = []
        first = self.cells[0]
        previous = first
        heading = _heading(first,self.cells[1])
        for node in self.cells[1:]:
            next_heading = _heading(previous,node)
            if next_heading != heading:
                out.append((first,previous))
                first,heading = previous,next_heading
            previous = node
        return tuple(out)+((first,previous),)


class NoDryRoute(ValueError):
    """No input was authorized; distinguish missing terrain from exclusion."""


def _heading(a: Cell, b: Cell) -> Cell:
    return b[0]-a[0],b[1]-a[1],b[2]-a[2]


def _distance(a: Cell, b: Cell) -> int:
    return abs(a[0]-b[0])+abs(a[2]-b[2])


class _Search:
    def __init__(self, rows: Rows, bounds: GroundBounds, budget: int):
        self.rows = rows
        self.bounds = bounds
        self.budget = budget
        self.unknown = False

    def spend(self) -> None:
        if not self.budget:
            raise NoDryRoute("planning_budget")
        self.budget -= 1

    def inside(self, cell: Cell) -> bool:
        xmin,zmin,xmax,zmax = self.bounds
        x,_,z = cell
        return xmin<=x<=xmax and zmin<=z<=zmax

    def admit(self, roles: TerrainRoles, *, dry_body=None) -> bool:
        state = fit(roles,self.rows,dry_body=dry_body)
        self.unknown |= state is TerrainFit.UNKNOWN
        return state is TerrainFit.CLEAR

    def ground(self, start: Cell, end: Cell | frozenset[Cell], *,
               excluded_heading: Cell | None=None) -> tuple[Cell, ...]:
        if not self.admit(standing_box(start,start)):
            return ()
        # Retain the direction per search state. Among paths of equal
        # length prefer fewer turns instead of whichever equal-cost parent
        # reached the cell first.
        if isinstance(end, frozenset):
            if not end:
                return ()
            x,_,z=zip(*end,strict=True)
            x0,x1,z0,z1=min(x),max(x),min(z),max(z)
            def distance(p):
                return max(x0-p[0],p[0]-x1,0)+max(z0-p[2],p[2]-z1,0)

            reached=end.__contains__
            rising=False
        else:
            def distance(p):
                return _distance(p,end)

            def reached(p):
                return p==end

            rising=end[1]==start[1]+1
        serial = count()
        initial = start, None
        queue = [(distance(start),0,0,next(serial),initial)]
        costs = {initial:(0,0)}
        previous = {}
        while queue:
            _,turns,steps,_,state = heappop(queue)
            if costs[state] != (steps,turns):
                continue
            self.spend()
            cell,heading = state
            if reached(cell):
                path = deque((cell,))
                while state!=initial:
                    state=previous[state]
                    path.appendleft(state[0])
                return tuple(path)
            for dx,dz in _DIRECTIONS:
                x,y,z = cell
                step_heading = dx,0,dz
                if (state==initial and excluded_heading==step_heading
                        or rising and heading==(-dx,0,-dz)):
                    continue
                # A jump is available once, only after a same-heading lower
                # edge. The settled upper route can then turn as usual.
                can_rise = rising and y==start[1] and heading==step_heading
                for height in ((y,y+1) if can_rise else (y,)):
                    nxt = x+dx,height,z+dz
                    if not self.inside(nxt):
                        continue
                    next_state = nxt,step_heading
                    next_turns = turns + int(heading is not None and heading!=step_heading)
                    next_cost = steps+1,next_turns
                    if next_state in costs and costs[next_state]<=next_cost:
                        continue
                    if height==y:
                        usable=self.admit(standing_box(cell,nxt))
                    else:
                        usable=self.admit(rise_envelope(cell,nxt),dry_body=frozenset((cell,nxt)))
                    if usable:
                        costs[next_state]=next_cost
                        previous[next_state]=state
                        heappush(queue,(steps+1+distance(nxt),next_turns,steps+1,next(serial),next_state))
        return ()

    def lower(self, start: Cell, goal: Cell, *, excluded_heading: Cell | None=None) -> tuple[Cell, ...]:
        candidates = []
        for dx,dz in _DIRECTIONS:
            for n in (2,3):
                lip=goal[0]-n*dx,start[1],goal[2]-n*dz
                landing=(lip[0]+dx,goal[1],lip[2]+dz)
                if not self.inside(lip) or not self.inside(landing):
                    continue
                candidates.append((_distance(start,lip)+n,lip,landing,dx,dz,n))
        for _,lip,landing,dx,dz,n in sorted(candidates):
            self.spend()
            if lip==start and excluded_heading==(dx,0,dz):
                continue
            top,bottom,transit,coast=drop_phases(lip,landing,goal)
            if not all((
                self.admit(top,dry_body=frozenset()),
                self.admit(bottom),
                self.admit(transit,dry_body=transit.body&bottom.body),
                self.admit(coast,dry_body=frozenset()),
            )):
                continue
            upper=self.ground(start,lip,excluded_heading=excluded_heading)
            if upper:
                return upper+tuple((lip[0]+i*dx,goal[1],lip[2]+i*dz) for i in range(1,n+1))
        return ()


def plan_dry_route(rows: Rows, start: Cell, goal: HorizontalGoal, bounds: GroundBounds, *,
                   max_work: int=2048, excluded_heading: Cell | None=None,
                   goal_y: int | None=None) -> DryRoute:
    """Choose the exact height or a proved stance at this X/Z within one level."""
    if type(max_work) is not int or not 1<=max_work<=2048:
        raise ValueError("invalid dry route work limit")
    try:
        air = _dry_states().air
    except ValueError as error:
        raise NoDryRoute("stock_navigation_geometry_unavailable") from error
    x,z=goal
    end=x,start[1],z
    search=_Search(rows,bounds,max_work)
    if not search.inside(start) or not search.inside(end):
        raise NoDryRoute("outside_terrain_window")
    # A lower stance is eligible only below known dry air under the same
    # horizontal target, not when upper support is simply missing.
    under=x,end[1]-1,z
    above=x,end[1]+1,z
    path=()
    if goal_y in (None,under[1]) and end[1]>-63 and rows.get(under) in ((air,None),(air,air)):
        path=search.lower(start,under,excluded_heading=excluded_heading)
    elif goal_y in (None,end[1]):
        path=search.ground(start,end,excluded_heading=excluded_heading)
    if (not path and goal_y in (None,above[1]) and end[1]<317
            and search.admit(standing_box(above,above))):
        path=search.ground(start,above,excluded_heading=excluded_heading)
    if not path:
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
    return DryRoute(path)

def plan_dry_region(rows: Rows, start: Cell, targets: frozenset[Cell], bounds: GroundBounds, *,
                    excluded_heading: Cell | None=None) -> DryRoute:
    """One same-plane search to any admissible interior target."""
    search=_Search(rows,bounds,2048)
    path=search.ground(start,targets,excluded_heading=excluded_heading)
    if not path:
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
    return DryRoute(path)
