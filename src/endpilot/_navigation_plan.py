"""Bounded route planning over one immutable dry terrain observation."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto
from heapq import heappop, heappush
from itertools import count

from ._navigation_terrain import (
    Cell, Rows, TerrainFit, TerrainRoles, drop_phases, dry_body_open, fit, fit_standing, rise_envelope, standing_box,
)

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
    def __init__(self, rows: Rows, bounds: GroundBounds, budget: int, *, admit_top_slab=False, sand_floors=None):
        self.rows = rows
        self.bounds = bounds
        self.budget = budget
        self.unknown = False
        self.admit_top_slab = admit_top_slab
        self.sand_floors = sand_floors

    def spend(self) -> None:
        if not self.budget:
            raise NoDryRoute("planning_budget")
        self.budget -= 1

    def inside(self, cell: Cell) -> bool:
        xmin,zmin,xmax,zmax = self.bounds
        x,_,z = cell
        return xmin<=x<=xmax and zmin<=z<=zmax

    def admit(self, roles: TerrainRoles, *, dry_body=None, allow_sand=True) -> bool:
        return self.clear(fit(roles,self.rows,dry_body=dry_body,
                              sand_floors=self.sand_floors if allow_sand else None))

    def stand(self, start: Cell, end: Cell) -> bool:
        return self.clear(fit_standing(start,end,self.rows,feet_y=start[1],
                                       admit_top_slab=self.admit_top_slab,sand_floors=self.sand_floors))

    def clear(self, state: TerrainFit) -> bool:
        self.unknown |= state is TerrainFit.UNKNOWN
        return state is TerrainFit.CLEAR

    def admit_drop(self, lip: Cell, landing: Cell, stop: Cell) -> bool:
        top,bottom,transit,coast=drop_phases(lip,landing,stop)
        return all((
            self.admit(top,dry_body=frozenset()),
            self.admit(bottom),
            self.admit(transit,dry_body=transit.body&bottom.body),
            self.admit(coast,dry_body=frozenset()),
        ))

    def traverse(self, start: Cell, ends: frozenset[Cell], *,
                 excluded_heading: Cell | None, vertical: bool, height_goal: int | None=None,
                 reverse_opening: bool=False) -> Iterator[DryRoute]:
        if not ends or not self.stand(start,start):
            return
        xs,_,zs=zip(*ends,strict=True)
        x0,x1,z0,z1=min(xs),max(xs),min(zs),max(zs)

        def distance(p):
            return max(x0-p[0],p[0]-x1,0)+max(z0-p[2],p[2]-z1,0)

        serial=count()
        initial=start,None,False,False  # position, heading, fresh runway, used height
        queue=[(distance(start),0,0,0,next(serial),initial)]
        costs={initial:(0,0,0)}
        previous={}
        while queue:
            _,changes,turns,steps,_,state=heappop(queue)
            if costs[state]!=(steps,changes,turns):
                continue
            self.spend()
            cell,heading,runup,used_height=state
            if cell in ends:
                path=deque()
                drop_length=0
                while state!=initial:
                    state,edge=previous[state]
                    path.extendleft(reversed(edge))
                    # Multiple drops can only use the composed two-cell macro.
                    if len(edge)>1:
                        drop_length=len(edge)
                path.appendleft(start)
                yield DryRoute(tuple(path),proved_drop_runout=2 if drop_length==2 else None)
                continue
            for direction,edge in self.successors(state,ends,vertical,excluded_heading,height_goal,
                                                   reverse_opening=reverse_opening):
                y_changed=edge[-1][1]!=cell[1]
                following=edge[-1],direction,not y_changed,used_height or y_changed
                next_cost=(steps+len(edge),changes+int(y_changed),
                           turns+int(heading is not None and heading!=direction))
                if following in costs and costs[following]<=next_cost:
                    continue
                costs[following]=next_cost
                previous[following]=state,edge
                n,h,t=next_cost
                heappush(queue,(n+distance(edge[-1]),h,t,n,next(serial),following))

    def successors(self, state, ends, vertical, excluded_heading, height_goal=None, *, reverse_opening=False):
        cell,heading,runup,used_height=state
        x,y,z=cell
        for dx,dz in _DIRECTIONS:
            direction=dx,0,dz
            first_reverse = heading is None and direction==excluded_heading
            if (heading is None and first_reverse!=reverse_opening
                    or used_height and heading==(-dx,0,-dz)):
                continue
            level=x+dx,y,z+dz
            if not self.inside(level):
                continue
            if self.stand(cell,level):
                yield direction,(level,)
                # The foot cell is empty and the cell below is solid. A rise
                # needs the first as support; a drop needs the second clear.
                continue
            if not vertical or first_reverse:
                # The reversal is only proved on a level, dry first edge.
                continue
            if y<317 and (height_goal is None or y<height_goal) and runup and heading==direction:
                upper=x+dx,y+1,z+dz
                if self.admit(rise_envelope(cell,upper),dry_body=frozenset((cell,upper)),allow_sand=False):
                    yield direction,(upper,)
            if (y<=-63 or used_height and not runup
                    or height_goal is not None and (y<=height_goal or not runup or heading!=direction)):
                continue
            landing=x+dx,y-1,z+dz
            runout=x+2*dx,y-1,z+2*dz
            stop=x+3*dx,y-1,z+3*dz
            # Three-cell coasting is the legacy one-drop terminal program.
            # Only select it atomically, with no other height transition.
            if not used_height and stop in ends and self.admit_drop(cell,landing,stop):
                yield direction,(landing,runout,stop)
            if self.inside(runout) and self.admit_drop(cell,landing,runout):
                yield direction,(landing,runout)


def _one_xz_targets(rows, start, goal, goal_y, *, flat_only):
    x,z=goal
    _,y,_=start
    if not flat_only and goal_y in (y-2,y+2) and -63<=goal_y<=317:
        return frozenset(((x,goal_y,z),))
    wanted=set()
    if goal_y in (None,y):
        wanted.add((x,y,z))
    if not flat_only:
        below=(x,y-1,z)
        if y>-63 and goal_y in (None,y-1) and dry_body_open(rows.get(below)):
            wanted.add(below)
        if y<317 and goal_y in (None,y+1):
            wanted.add((x,y+1,z))
    return frozenset(wanted)


class PointSupport(Enum):
    ORDINARY = auto()
    SAME_PLANE_TOP_SLAB = auto()


def point_support(rows: Rows, start: Cell, goal: HorizontalGoal, goal_y: int | None) -> PointSupport:
    # Preserve the published point modes: XZ may select another height
    # when its start is already proved; Foot can request this plane exactly.
    if goal_y not in (None,start[1]):
        return PointSupport.ORDINARY
    cells=start,(goal[0],start[1],goal[1])
    fits=tuple(fit_standing(c,c,rows,feet_y=start[1]) for c in cells)
    if (goal_y is None and fits[0] is not TerrainFit.UNKNOWN) or TerrainFit.UNKNOWN not in fits:
        return PointSupport.ORDINARY
    if all(state is TerrainFit.CLEAR or state is TerrainFit.UNKNOWN and
            fit_standing(c,c,rows,feet_y=start[1],admit_top_slab=True) is TerrainFit.CLEAR
           for c,state in zip(cells,fits,strict=True)):
        return PointSupport.SAME_PLANE_TOP_SLAB
    return PointSupport.ORDINARY


def _dry_route_candidates(rows: Rows, start: Cell, goal: HorizontalGoal, bounds: GroundBounds, *,
                   max_work: int=2048, excluded_heading: Cell | None=None,
                   goal_y: int | None=None, flat_only: bool=False, sand_floors=None,
                   detour: tuple[Rows, GroundBounds] | None=None,
                   allow_flat_reverse: bool=False, projected=None,
                   support: PointSupport=PointSupport.ORDINARY) -> Iterator[DryRoute]:
    """Bounded traversal over full dry stances, with exact endpoint semantics."""
    slab_plane=support is PointSupport.SAME_PLANE_TOP_SLAB
    if slab_plane:
        flat_only=True
        allow_flat_reverse=False
        detour=projected=sand_floors=None
    if type(max_work) is not int or not 1<=max_work<=2048:
        raise ValueError("invalid dry route work limit")
    try:
        candidates=_one_xz_targets(rows,start,goal,goal_y,flat_only=flat_only)
    except ValueError as error:
        raise NoDryRoute("stock_navigation_geometry_unavailable") from error
    search=_Search(rows,bounds,max_work,admit_top_slab=slab_plane,sand_floors=sand_floors)
    if not search.inside(start) or not search.inside((goal[0],start[1],goal[1])):
        raise NoDryRoute("outside_terrain_window")
    ends=frozenset(p for p in candidates if search.stand(p,p))
    if not ends:
        # A lower foot cell outside the proved dry ground-cover set is not
        # eligible. Its already watched stance may still prove it blocked.
        lower=(goal[0],start[1]-1,goal[1])
        if not flat_only and start[1]>-63 and goal_y in (None,lower[1]) and lower not in candidates:
            lower_fit=fit(standing_box(lower,lower),rows,sand_floors=sand_floors)
            if lower_fit is TerrainFit.UNKNOWN:
                search.unknown=True
            elif lower_fit is TerrainFit.BLOCKED:
                candidates=candidates|{lower}
            else:
                # A geometrically clear but unsupported action is not a blocker.
                raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
        if candidates and not search.unknown:
            raise NoDryRoute("goal_stance_blocked_in_window")
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
    height_goal=goal_y if not flat_only and goal_y in (start[1]-2,start[1]+2) else None
    found=False
    for route in search.traverse(start,ends,excluded_heading=excluded_heading,
                                 vertical=not flat_only,height_goal=height_goal):
        found=True
        yield route
    if not found and detour is not None and search.budget:
        # A proved straight-lane route keeps priority. Only a remaining
        # fraction of the original frontier budget is available to detour.
        alternate_rows,alternate_bounds = detour
        alternate = _Search(alternate_rows,alternate_bounds,search.budget)
        for route in alternate.traverse(start,ends,excluded_heading=excluded_heading,vertical=False):
            found=True
            yield route
        search.unknown |= alternate.unknown
        search.budget = alternate.budget
    if not found and allow_flat_reverse and excluded_heading is not None and search.budget:
        # Prefer every existing nonreverse opening, including the signed
        # detour. A reverse start may spend only the remaining work.
        for route in search.traverse(start,ends,excluded_heading=excluded_heading,vertical=not flat_only,
                                     height_goal=height_goal,reverse_opening=True):
            found=True
            yield route
    if not found and projected is not None and search.budget:
        # Revisit only within the original signed sections, sharing the
        # narrow pass's work limit and already proved target stances.
        search.rows,search.bounds=projected
        for route in search.traverse(start,ends,excluded_heading=excluded_heading,vertical=not flat_only,
                                     height_goal=height_goal):
            found=True
            yield route
    if not found:
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")


def plan_dry_route(rows: Rows, start: Cell, goal: HorizontalGoal, bounds: GroundBounds, *,
                   max_work: int=2048, excluded_heading: Cell | None=None,
                   goal_y: int | None=None, flat_only: bool=False) -> DryRoute:
    return next(_dry_route_candidates(rows,start,goal,bounds,max_work=max_work,
                                      excluded_heading=excluded_heading,goal_y=goal_y,flat_only=flat_only))


def plan_dry_region(rows: Rows, start: Cell, targets: frozenset[Cell], bounds: GroundBounds, *,
                    excluded_heading: Cell | None=None, adjacent_levels: bool=False,
                    allow_flat_reverse: bool=False) -> DryRoute:
    """One frontier for the selected set of interior stances."""
    search=_Search(rows,bounds,2048,admit_top_slab=not adjacent_levels)
    if adjacent_levels:
        candidates={cell for x,_,z in targets for cell in _one_xz_targets(rows,start,(x,z),None,flat_only=False)
                    if cell[1]!=start[1]}
        targets=frozenset(cell for cell in candidates if search.admit(standing_box(cell,cell)))
    route=next(search.traverse(start,targets,excluded_heading=excluded_heading,vertical=adjacent_levels),None)
    if (route is None and not adjacent_levels and allow_flat_reverse
            and excluded_heading is not None and search.budget):
        route=next(search.traverse(start,targets,excluded_heading=excluded_heading,
                                   vertical=False,reverse_opening=True),None)
    if route is not None:
        return route
    raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
