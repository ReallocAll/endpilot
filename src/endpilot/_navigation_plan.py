"""Bounded A* over one immutable signed dry terrain view."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from ._navigation_terrain import Cell, Rows, TerrainFit, fit_drop, fit_rise, fit_standing

_DIRECTIONS=((0,1),(1,0),(0,-1),(-1,0))
type GroundBounds = tuple[int,int,int,int]


@dataclass(frozen=True, slots=True)
class DryRoute:
    cells: tuple[Cell, ...]
    # Number of lower columns proved atomically by the single drop edge.
    # Subsequent flat travel does not authorize a longer airborne runout.
    proved_drop_runout: int | None = None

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
                         excluded_heading: Cell, max_work: int = 2048) -> Iterator[DryRoute]:
    """One frontier with a shared work budget and exact endpoint height.

    A distinct height admits just one monotonic unit change. A drop is an
    atomic landing plus runway, not a sequence of guessed airborne cells.
    Equal-height endpoints retain the original flat search.
    """
    if type(max_work) is not int or not 1 <= max_work <= 2048:
        raise ValueError("invalid dry route work limit")
    height = goal[1] - start[1]
    if (height not in (-1, 0, 1) or start[::2] == goal[::2]
            or not all(-63 <= p[1] <= 317 for p in (start, goal))):
        raise NoDryRoute("outside_terrain_window")
    x0, z0, x1, z1 = bounds

    def inside(cell):
        return x0 <= cell[0] <= x1 and z0 <= cell[2] <= z1

    def distance(cell):
        return abs(cell[0] - goal[0]) + abs(cell[2] - goal[2])

    if not inside(start) or not inside(goal):
        raise NoDryRoute("outside_terrain_window")

    unknown = False

    def clear(fit):
        nonlocal unknown
        unknown |= fit is TerrainFit.UNKNOWN
        return fit is TerrainFit.CLEAR

    if not clear(fit_standing(goal, goal, rows)):
        raise NoDryRoute("geometry_unproven" if unknown else "goal_stance_blocked_in_window")
    if not clear(fit_standing(start, start, rows)):
        raise NoDryRoute("geometry_unproven" if unknown else "opening_stance_blocked")

    def successors(cell, heading):
        x, y, z = cell
        used_height = y != start[1]
        for dx, dz in _DIRECTIONS:
            direction = dx, 0, dz
            if (heading is None and direction == excluded_heading
                    or used_height and heading == (-dx, 0, -dz)):
                continue
            level = x + dx, y, z + dz
            if not inside(level):
                continue
            if clear(fit_standing(cell, level, rows)):
                yield direction, (level,)
                # A proved flat edge's empty body and full floor contradict
                # the support for a rise and the air needed by a drop.
                continue
            if used_height:
                continue
            if height == 1 and heading == direction:
                upper = x + dx, y + 1, z + dz
                if clear(fit_rise(cell, upper, rows)):
                    yield direction, (upper,)
            elif height == -1:
                landing = x + dx, y - 1, z + dz
                runout = x + 2 * dx, y - 1, z + 2 * dz
                stop = x + 3 * dx, y - 1, z + 3 * dz
                if stop == goal and clear(fit_drop(cell, landing, stop, rows)):
                    yield direction, (landing, runout, stop)
                if inside(runout) and clear(fit_drop(cell, landing, runout, rows)):
                    yield direction, (landing, runout)

    serial = count()
    initial = start, None
    queue = [(distance(start), 0, 0, 0, next(serial), initial)]
    costs = {initial: (0, 0, 0)}
    previous = {}
    found = False
    while queue:
        _, changes, turns, steps, _, state = heappop(queue)
        if costs[state] != (steps, changes, turns):
            continue
        if not max_work:
            raise NoDryRoute("planning_budget")
        max_work -= 1
        cell, heading = state
        if cell == goal:
            path = deque()
            drop_runout = None
            cursor = state
            while cursor != initial:
                cursor, edge = previous[cursor]
                path.extendleft(reversed(edge))
                if len(edge) > 1:
                    drop_runout = len(edge)
            path.appendleft(start)
            found = True
            yield DryRoute(tuple(path), proved_drop_runout=drop_runout)
            continue
        for direction, edge in successors(cell, heading):
            following = edge[-1], direction
            next_cost = (steps + len(edge), changes + int(edge[-1][1] != cell[1]),
                         turns + int(heading is not None and heading != direction))
            if following in costs and costs[following] <= next_cost:
                continue
            costs[following] = next_cost
            previous[following] = state, edge
            n, h, t = next_cost
            heappush(queue, (n + distance(edge[-1]), h, t, n, next(serial), following))
    if not found:
        raise NoDryRoute("geometry_unproven" if unknown else "ordinary_plan_unavailable")
