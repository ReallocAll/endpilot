"""Bounded A* over one immutable signed dry terrain view."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count

from ._navigation_sand import AdjacentSandObservation, AdjacentSandNeed, centered_backing_scope
from ._navigation_terrain import (
    Cell, Rows, TerrainFit, RegisteredHalo, dry_grass_feet_owners, dry_calibrated_crossing,
    complete_cluster_departure,
    fit_drop, fit_rise, fit_standing,
)

_DIRECTIONS=((0,1),(1,0),(0,-1),(-1,0))
type GroundBounds = tuple[int,int,int,int]


@dataclass(frozen=True, slots=True)
class DryRoute:
    cells: tuple[Cell, ...]
    # (lip index, number of lower columns) for each individually proved drop.
    # Subsequent flat travel does not authorize a longer airborne runout.
    proved_drop_runouts: tuple[tuple[int, int], ...] = ()
    sand_dependencies: frozenset[Cell] = frozenset()

    @property
    def proved_drop_runout(self) -> int | None:
        """The former single-drop diagnostic for routes with one drop."""
        return self.proved_drop_runouts[0][1] if len(self.proved_drop_runouts) == 1 else None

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


@dataclass(frozen=True, slots=True)
class PendingSandRoute:
    """Observation candidate only; never a DryRoute or a movement proof."""
    cells: tuple[Cell, ...]
    need: AdjacentSandNeed


class NoDryRoute(ValueError):
    """No complete route was proved in the current signed view."""


@dataclass(slots=True)
class DryWorkBudget:
    """One bound on A* work shared by all stages of an owned action."""

    remaining: int = 2048

    def __post_init__(self):
        if type(self.remaining) is not int or not 0 <= self.remaining <= 2048:
            raise ValueError("invalid shared dry route work limit")

    def spend(self):
        if not self.remaining:
            raise NoDryRoute("planning_budget")
        self.remaining -= 1


def _heading(a: Cell,b: Cell) -> Cell:
    return tuple(y-x for x,y in zip(a,b,strict=True))


def dry_route_candidates(rows: Rows, start: Cell, goal: Cell, bounds: GroundBounds, *,
                         excluded_heading: Cell, max_work: int = 2048,
                         height_bounds: tuple[int, int] | None = None,
                         ordinary_nonmonotone: bool = False,
                         ordinary_multi_rise: bool = False,
                         work_budget: DryWorkBudget | None = None,
                         sand_registered: frozenset[Cell] | RegisteredHalo | None = None,
                         allow_gravel_halo: bool = False,
                         flat_reverse_only: bool = False,
                         allow_grass_feet: bool = False, allow_calibrated_opening: bool = False,
                         allow_composed_opening: bool = False,
                         allow_calibrated_crossing: bool = False,
                         allow_centered_rise: bool = False,
                         turn_opening_rise: bool = False, direct_drop: bool = False,
                         allow_departure_cluster: bool = False,
                         reverse_drop_only: bool = False, reverse_rise_only: bool = False,
                         _observation: AdjacentSandObservation | None = None, phase_context=None) -> Iterator[DryRoute | PendingSandRoute]:
    """One frontier with a shared work budget and exact endpoint height.

    Without additional signed height rows an exact adjacent goal admits one
    monotonic unit change. With a predeclared height band, separated unit
    phases can compose. Each drop owns an atomic landing plus runway.
    """
    if type(max_work) is not int or not 1 <= max_work <= 2048:
        raise ValueError("invalid dry route work limit")
    height = goal[1] - start[1]
    experiment = phase_context is not None
    if experiment and (phase_context.rows is not rows or not reverse_rise_only or not allow_centered_rise
            or not ordinary_nonmonotone or height != 0 or height_bounds != (start[1],start[1]+1)
            or excluded_heading != (0,0,-1) or sand_registered is not None or allow_gravel_halo
            or ordinary_multi_rise or flat_reverse_only or reverse_drop_only or turn_opening_rise
            or allow_grass_feet or allow_calibrated_opening or allow_composed_opening
            or allow_calibrated_crossing or direct_drop or allow_departure_cluster or _observation is not None):
        raise NoDryRoute("experimental_phase_scope_unavailable")
    backed_rise = (allow_centered_rise and not turn_opening_rise and not allow_gravel_halo
                   and excluded_heading == (0, 0, -1)
                   and centered_backing_scope(start, goal, sand_registered))
    if _observation is not None and (_observation.rows is not rows or height or height_bounds is not None
            or sand_registered is not None or allow_gravel_halo or ordinary_nonmonotone
            or ordinary_multi_rise or flat_reverse_only or allow_grass_feet or allow_calibrated_opening
            or allow_composed_opening or allow_calibrated_crossing or allow_centered_rise
            or turn_opening_rise or direct_drop or allow_departure_cluster or reverse_drop_only or reverse_rise_only):
        raise NoDryRoute("sand_observation_scope_unavailable")
    if reverse_rise_only and not experiment and (not allow_centered_rise or goal != (start[0],start[1]+1,start[2]-1)
            or height_bounds != (start[1],goal[1]) or excluded_heading != (0,0,-1)
            or sand_registered is not None or allow_gravel_halo or ordinary_nonmonotone
            or ordinary_multi_rise or flat_reverse_only or reverse_drop_only or turn_opening_rise
            or allow_grass_feet or allow_calibrated_opening or allow_composed_opening
            or allow_calibrated_crossing or direct_drop or allow_departure_cluster):
        raise NoDryRoute("reverse_rise_scope_unavailable")
    if reverse_drop_only and (height != -1 or height_bounds != (goal[1], start[1])
            or excluded_heading != (0, 0, -1) or goal[0] != start[0] or goal[2] >= start[2]
            or ordinary_nonmonotone or ordinary_multi_rise or sand_registered is not None
            or allow_gravel_halo or flat_reverse_only or allow_grass_feet or allow_calibrated_opening
            or allow_composed_opening or allow_calibrated_crossing or allow_centered_rise
            or turn_opening_rise or direct_drop or allow_departure_cluster):
        raise NoDryRoute("reverse_drop_scope_unavailable")
    if direct_drop and (height != -2 or height_bounds != (goal[1], start[1])
                        or ordinary_nonmonotone or sand_registered is not None or flat_reverse_only
                        or all(a != b for a,b in zip(start[::2],goal[::2],strict=True))):
        raise NoDryRoute("direct_descent_scope_unavailable")
    if allow_centered_rise and not experiment and (height < 1 or height_bounds != (start[1], goal[1])
                                or ordinary_nonmonotone
                                or sand_registered is not None and not backed_rise or flat_reverse_only):
        raise NoDryRoute("ordinary_height_band_unproved")
    if turn_opening_rise and (not allow_centered_rise or height != 1
                              or excluded_heading != (0, 0, -1)):
        raise NoDryRoute("ordinary_height_band_unproved")
    if flat_reverse_only and (height or height_bounds is not None or sand_registered is not None):
        raise NoDryRoute("flat_reverse_scope_unavailable")
    if ordinary_nonmonotone and (height_bounds is None or sand_registered is not None or flat_reverse_only):
        raise NoDryRoute("ordinary_height_band_unproved")
    if sand_registered is not None and (height or height_bounds is not None) and not backed_rise:
        raise NoDryRoute("sand_height_unproved")
    band = height_bounds if height_bounds is not None else (min(start[1], goal[1]), max(start[1], goal[1]))
    ymin, ymax = band
    if ordinary_multi_rise and (height < 2 or height_bounds != (start[1], goal[1])
                                or flat_reverse_only or sand_registered is not None):
        raise NoDryRoute("ordinary_height_band_unproved")
    if (not ordinary_multi_rise and abs(height) > (2 if height_bounds is not None else 1)
            or start[::2] == goal[::2] or not -63 <= ymin <= ymax <= 317
            or not all(ymin <= p[1] <= ymax for p in (start, goal))):
        raise NoDryRoute("outside_terrain_window")
    # A nonlevel exact target admits monotonic progress only. Equal-height
    # destinations may use proved detours within the registered band.
    composed = height_bounds is not None
    level_feet = (allow_grass_feet and not flat_reverse_only and not height
                  and height_bounds is None and sand_registered is None)
    grass_feet = dry_grass_feet_owners(rows) if level_feet else frozenset()
    calibrated_level = (allow_calibrated_crossing and not flat_reverse_only and not height
                        and height_bounds is None and sand_registered is None)
    calibrated_feet = (dry_calibrated_crossing(start, goal, rows, allow_opening=allow_calibrated_opening,
                                                   allow_composed_opening=allow_composed_opening)
                       if (level_feet or calibrated_level) and not grass_feet else frozenset())
    departure = None
    if allow_departure_cluster:
        if not flat_reverse_only or height or height_bounds is not None or sand_registered is not None:
            raise NoDryRoute("departure_scope_unavailable")
        departure = complete_cluster_departure(start, excluded_heading[::2], rows)
        if departure is None:
            raise NoDryRoute("geometry_unproven")
    opening_feet = start in calibrated_feet
    onward_feet = calibrated_feet - {start}
    # A multidirectional profile still calibrates only this directed
    # corridor; a detour cannot enter or leave a contact on its other axis.
    calibrated_direction = ((int(goal[0]>start[0])-int(goal[0]<start[0]),
                             int(goal[2]>start[2])-int(goal[2]<start[2]))
                            if calibrated_feet else None)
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

    def stance(cell):
        if experiment:
            return clear(phase_context.standing(cell,cell))
        if _observation is not None:
            return _observation.edge(cell, cell) is not None
        return clear(fit_standing(cell, cell, rows, sand_registered=sand_registered,
                                 allow_gravel_halo=allow_gravel_halo, _grass_feet=grass_feet))

    if not stance(goal):
        raise NoDryRoute("geometry_unproven" if unknown else "goal_stance_blocked_in_window")
    if departure is None and not opening_feet and not stance(start):
        raise NoDryRoute("geometry_unproven" if unknown else "opening_stance_blocked")

    # A calibrated opening is not a stationary stance permission: the first
    # directed sweep must prove the opening and departure together. Never
    # reuse that permission on a later edge.
    def successors(cell, heading, runup, used_height):
        x, y, z = cell
        for dx, dz in _DIRECTIONS:
            if backed_rise and (cell != start or (dx, dz) != (0, 1)):
                continue
            direction = dx, 0, dz
            reverse = direction == excluded_heading
            if reverse_drop_only and not reverse:
                continue
            if reverse_rise_only and ((not experiment and heading is not None) or heading is None and not reverse):
                continue
            if direct_drop and (dx * (goal[0] - start[0]) + dz * (goal[2] - start[2]) <= 0):
                continue
            if (heading is None and reverse != (flat_reverse_only or reverse_drop_only or reverse_rise_only)
                    or used_height and heading == (-dx, 0, -dz)):
                continue
            first_turn = turn_opening_rise and heading is None
            if first_turn and sum(a*b for a,b in zip(direction,excluded_heading,strict=True)):
                continue
            level = x + dx, y, z + dz
            if not inside(level):
                continue
            if departure is not None and (heading is None or cell == departure[0] and heading == excluded_heading):
                # The shared role proof owns exactly these two contiguous
                # opening edges. Afterwards every edge is ordinary geometry.
                if direction == excluded_heading and level == departure[int(heading is not None)]:
                    yield direction, (level,)
                continue
            if _observation is not None:
                if _observation.edge(cell, level) is not None:
                    yield direction, (level,)
                continue
            level_fit = (phase_context.standing(cell,level) if experiment else
                         fit_standing(cell, level, rows, sand_registered=sand_registered,
                                      allow_gravel_halo=allow_gravel_halo, _grass_feet=grass_feet,
                                      _calibrated_feet=calibrated_feet if heading is None else onward_feet,
                                      _calibrated_direction=calibrated_direction))
            if clear(level_fit):
                if not first_turn and not (experiment and heading is None):
                    yield direction, (level,)
                # A proved flat edge's empty body and full floor contradict
                # the support for a rise and the air needed by a drop.
                continue
            if used_height and (not composed or not runup):
                continue
            # A centered original +Z opening can launch directly from
            # rest. It is not a runway for subsequent rises.
            opening_rise = (allow_centered_rise and (height == 1 or experiment) and heading is None
                            and cell == start and (direction == (0, 0, 1) or first_turn or reverse_rise_only)
                            and excluded_heading == (0, 0, -1))
            if (y < ymax and (ordinary_nonmonotone or (height >= 0 and (height == 0 or y < goal[1])))
                    and (opening_rise or runup and (heading == direction or allow_centered_rise
                        and not used_height and heading is not None
                        and sum(a*b for a,b in zip(heading,direction,strict=True)) == 0))):
                upper = x + dx, y + 1, z + dz
                fit = (phase_context.rise(cell,upper) if experiment else
                       fit_rise(cell, upper, rows, sand_registered=sand_registered) if backed_rise
                       else fit_rise(cell, upper, rows))
                if clear(fit):
                    yield direction, (upper,)
            if y > ymin and (ordinary_nonmonotone or (height <= 0 and (height == 0 or y > goal[1]))):
                # A second monotonic descent uses a fresh same-heading flat
                # approach. Neither the preceding drop's runway nor a
                # direct turn into the next descent establishes it.
                if (height == -2 or reverse_drop_only or ordinary_nonmonotone and used_height) and (not runup or heading != direction):
                    continue
                drop_height = 2 if direct_drop else 1
                if y - drop_height < ymin:
                    continue
                landing = x + dx, y - drop_height, z + dz
                runout = x + 2 * dx, y - drop_height, z + 2 * dz
                stop = x + 3 * dx, y - drop_height, z + 3 * dz
                if not used_height and stop == goal and clear(phase_context.drop(cell,landing,stop) if experiment else fit_drop(cell, landing, stop, rows)):
                    yield direction, (landing, runout, stop)
                if inside(runout) and clear(phase_context.drop(cell,landing,runout) if experiment else fit_drop(cell, landing, runout, rows)):
                    yield direction, (landing, runout)

    serial = count()
    initial = start, None, False, False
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
        if work_budget is not None:
            work_budget.spend()
        cell, heading, runup, used_height = state
        if cell == goal:
            edges = deque()
            cursor = state
            while cursor != initial:
                cursor, edge = previous[cursor]
                edges.appendleft(edge)
            cells = [start]
            drop_runouts = []
            for edge in edges:
                if len(edge) > 1:
                    drop_runouts.append((len(cells) - 1, len(edge)))
                cells.extend(edge)
            found = True
            if _observation is None:
                yield DryRoute(tuple(cells), tuple(drop_runouts))
            else:
                need = _observation.request(cells)
                if need is not None:
                    yield PendingSandRoute(tuple(cells), need)
                return
            continue
        for direction, edge in successors(cell, heading, runup, used_height):
            changed = edge[-1][1] != cell[1]
            following = edge[-1], direction, not changed, used_height or changed
            next_cost = (steps + len(edge), changes + int(changed),
                         turns + int(heading is not None and heading != direction))
            if following in costs and costs[following] <= next_cost:
                continue
            costs[following] = next_cost
            previous[following] = state, edge
            n, h, t = next_cost
            heappush(queue, (n + distance(edge[-1]), h, t, n, next(serial), following))
    if not found:
        raise NoDryRoute("geometry_unproven" if unknown else "ordinary_plan_unavailable")
