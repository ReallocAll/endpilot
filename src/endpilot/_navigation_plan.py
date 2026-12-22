"""Bounded same-height A* over one immutable signed dry terrain view."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from ._navigation_terrain import Cell, Rows, TerrainFit, fit_standing

_DIRECTIONS=((0,1),(1,0),(0,-1),(-1,0))
type GroundBounds = tuple[int,int,int,int]


@dataclass(frozen=True, slots=True)
class DryRoute:
    cells: tuple[Cell, ...]

    @property
    def spans(self) -> tuple[tuple[Cell, Cell], ...]:
        if len(self.cells)<2:
            return ()
        out=[]
        first=previous=self.cells[0]
        heading=_heading(first,self.cells[1])
        for node in self.cells[1:]:
            next_heading=_heading(previous,node)
            if next_heading!=heading:
                out.append((first,previous))
                first,heading=previous,next_heading
            previous=node
        return tuple(out)+((first,previous),)


class NoDryRoute(ValueError):
    """No complete route was proved in the current signed view."""


def _heading(a: Cell,b: Cell) -> Cell:
    return tuple(y-x for x,y in zip(a,b,strict=True))


def dry_route_candidates(rows: Rows, start: Cell, goal: Cell, bounds: GroundBounds, *,
                         excluded_heading: Cell, max_work: int=2048) -> Iterator[DryRoute]:
    """One frontier, with a work budget shared by all candidate routes."""
    if type(max_work) is not int or not 1<=max_work<=2048:
        raise ValueError("invalid dry route work limit")
    if start[1]!=goal[1] or start==goal:
        raise NoDryRoute("outside_terrain_window")
    x0,z0,x1,z1=bounds

    def inside(cell):
        return x0<=cell[0]<=x1 and z0<=cell[2]<=z1

    def distance(cell):
        return abs(cell[0]-goal[0])+abs(cell[2]-goal[2])

    if not inside(start) or not inside(goal):
        raise NoDryRoute("outside_terrain_window")

    unknown=False

    def stand(a,b):
        nonlocal unknown
        fit=fit_standing(a,b,rows)
        unknown |= fit is TerrainFit.UNKNOWN
        return fit is TerrainFit.CLEAR

    if not stand(goal,goal):
        raise NoDryRoute("geometry_unproven" if unknown else "goal_stance_blocked_in_window")
    if not stand(start,start):
        raise NoDryRoute("geometry_unproven" if unknown else "opening_stance_blocked")

    serial=count()
    initial=start,None
    queue=[(distance(start),0,0,next(serial),initial)]
    costs={initial:(0,0)}
    previous={}
    found=False
    while queue:
        _,turns,steps,_,state=heappop(queue)
        if costs[state]!=(steps,turns):
            continue
        if not max_work:
            raise NoDryRoute("planning_budget")
        max_work-=1
        cell,heading=state
        if cell==goal:
            path=deque((cell,))
            cursor=state
            while cursor!=initial:
                cursor=previous[cursor]
                path.appendleft(cursor[0])
            found=True
            yield DryRoute(tuple(path))
            continue
        x,y,z=cell
        for dx,dz in _DIRECTIONS:
            direction=dx,0,dz
            if heading is None and direction==excluded_heading:
                continue
            level=x+dx,y,z+dz
            if not inside(level) or not stand(cell,level):
                continue
            following=level,direction
            next_cost=steps+1,turns+int(heading is not None and heading!=direction)
            if following in costs and costs[following]<=next_cost:
                continue
            costs[following]=next_cost
            previous[following]=state
            n,t=next_cost
            heappush(queue,(n+distance(level),t,n,next(serial),following))
    if not found:
        raise NoDryRoute("geometry_unproven" if unknown else "ordinary_plan_unavailable")
