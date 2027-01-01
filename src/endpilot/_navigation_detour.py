"""Bounded dry detours continuing the side of a previous window exit."""

from dataclasses import dataclass
from fractions import Fraction
from heapq import heappop, heappush
from itertools import count, pairwise
from typing import TYPE_CHECKING, Generator

from ._navigation_edits import _WindowHandoff
from .navigation import Cell, NavigationPlan, NearXZGoal, _HORIZONTAL_STEPS
from ._terrain_proof import TerrainProof

if TYPE_CHECKING:
    from ._navigation_search import StandingSearch


@dataclass(frozen=True, slots=True)
class SideDetour:
    """An observed partial route. The final outward step is evidence only."""

    plan: NavigationPlan
    handoffs: tuple[_WindowHandoff, ...]
    onward: Cell
    reads: TerrainProof


def probe_side_detour(search: "StandingSearch", previous_origin: Cell) -> Generator[int, None, SideDetour | None]:
    """Try one side after admission and pass selection, leaving other searches intact.

    The caller supplies the preceding committed origin. Window history is
    unordered and cannot by itself identify which way the player approached.
    Exhausting the probe never establishes unreachability.
    """
    graph, start, launch = search.graph, search.start, search.launch
    rules, origins = graph.rules, search.window.window_origins
    if (not rules.prefer_feasible_ordinary or start != graph.origin
            or not origins or previous_origin not in origins or search.window.preferred_handoffs
            or not isinstance(search.goal.goal, NearXZGoal) or search.window.follow_partial is not None
            or rules.max_digs != 0 or rules.max_placements != 0 or search.can_use_passages
            or rules._ordinary_steps_only or graph.allow_parkour or launch.entry_edge is not None
            or launch.defer_walk_edge is not None or search.stance is not True):
        return
    radius = rules.search_radius
    axes = search.goal_bounds.axial_exits(start, 2 * radius)
    if not radius or not axes:
        return
    dx, dz = axes[0]
    x, _, z = start
    # The previous window ended on one side perpendicular to the goal.
    offset = (x - previous_origin[0]) * dz - (z - previous_origin[2]) * dx
    # After a forward exit a diagonal target may lie across a ridge.
    # Continue the actual lateral drift only when it leads away from
    # the secondary target axis. A failed probe never authorizes a drop.
    diagonal = len(axes) == 2
    if diagonal:
        along = (x - previous_origin[0]) * dx + (z - previous_origin[2]) * dz
        tx, tz = axes[1]
        if along != radius or offset * (tx * dz - tz * dx) >= 0:
            return
    elif abs(offset) != radius:
        return
    side = 1 if offset > 0 else -1
    metric = graph._window_metric(search.goal)
    if metric is None or metric(start) >= metric(previous_origin):
        return
    blocks = graph.blocks
    scanned = blocks._collect_navigation_reads or blocks.terrain_proof()
    limit = search.expanded + search.exit_credit(search.expanded)
    levels = (0, 1, -1) if graph.allow_vertical else (0,)
    if diagonal and graph.allow_vertical and graph.permits_ledge(2):
        levels += (-2,)
    weight = Fraction(rules.detour_heuristic_weight) * search.moves.walk
    windows = {start: graph}

    def advance(window, a, b):
        used = launch.used_ascents
        if (b in origins or (a, b) in used or (b, a) in used
                or not blocks.terrain.cruise_stance(b)):
            return None
        if not window.in_bounds(b):
            if a not in windows:
                windows[a] = graph._with_origin(a)
            if not window._window_handoff_open(a, b, b[0] - a[0], b[2] - a[2], next_window=windows[a]):
                return None
            window = windows[a]
        if search.walk_edge(window, a, b, first=a == start) is True:
            if a[1] - b[1] == 2:
                # A running descent can settle beyond this column. Only a
                # compact stop leaves the proven suffix at the same cell.
                return window if window.compact_drop(a, b, None) else None
            if window.edge(b, a) is True:
                return window
        return None

    def forward(cell):
        return (cell[0] - x) * dx + (cell[2] - z) * dz

    def priority(cell, cost):
        # Reward continuing around the obstacle for at most two windows,
        # then prefer the return towards the goal. Only queue order changes.
        lateral = ((cell[0] - x) * dz - (cell[2] - z) * dx) * side
        return cost - weight * (forward(cell) + min(lateral, 2 * radius))

    serial = count()
    queue = [(0, Fraction(), next(serial), start, start, (start,))]
    best = {(start, start): Fraction()}
    closed = set()
    while queue and search.expanded < limit:
        yield from search.pause()
        if search.timed_out() or not scanned.current:
            return
        _, cost, _, a, origin, path = heappop(queue)
        if (a, origin) in closed:
            continue
        closed.add((a, origin))
        search.expanded += 1
        window = windows[origin]
        with blocks._track_navigation_terrain(scanned):
            if a == start and not blocks.terrain.cruise_stance(a):
                return
            # Require real progress beyond the old face, not a closer point
            # inside the same pocket. Prove one further step in this window.
            onward = None
            if forward(a) >= radius + 2 and metric(a) < metric(start):
                for dy in levels[:3]:
                    b = a[0] + dx, a[1] + dy, a[2] + dz
                    if (b not in path and window.in_bounds(b) and metric(b) < metric(a)
                            and advance(window, a, b) is not None):
                        onward = b
                        break
            if onward is None:
                for sx, sz in _HORIZONTAL_STEPS:
                    for dy in levels:
                        # Only descend after a reversible approach, and leave
                        # the next launch on the ordinary walking surface.
                        if dy == -2 and (window is graph or path[-2][1] - a[1] == 2):
                            continue
                        b = a[0] + sx, a[1] + dy, a[2] + sz
                        if b in path:
                            continue
                        step = advance(window, a, b)
                        if step is None:
                            continue
                        key = b, step.origin
                        price = cost + search.moves.dry_price(step, a, b)
                        if key in closed or key in best and price >= best[key]:
                            continue
                        best[key] = price
                        heappush(queue, (priority(b, price), price, next(serial), *key, (*path, b)))
                continue
        if search.expanded + len(path) > limit:
            return
        # Reprice only the selected route. Keep the final step's reads but
        # don't charge it as movement or treat the partial endpoint as a goal.
        selected = blocks.terrain_proof()
        handoffs, total, window = [], Fraction(), graph
        for i, (source, landing) in enumerate(pairwise((*path, onward))):
            yield from search.pause()
            if search.timed_out() or not scanned.current or not selected.current:
                return
            search.expanded += 1
            with blocks._track_navigation_terrain(selected):
                if not i and not blocks.terrain.cruise_stance(source):
                    return
                step = advance(window, source, landing)
                if step is None:
                    return
                if step is not window:
                    handoffs.append(_WindowHandoff(source, landing, len(path) - i - 1, total, True, True))
                    window = step
                if landing != onward:
                    total += search.moves.dry_price(step, source, landing)
        if search.timed_out() or not selected.current:
            return
        plan = NavigationPlan(*search.args, "partial", path, cost=total, expanded=search.expanded)
        return SideDetour(plan, tuple(handoffs), onward, selected)
