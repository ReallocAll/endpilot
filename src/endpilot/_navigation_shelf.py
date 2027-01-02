"""Plan a wet window boundary only when an observed exit lies beyond it."""

from ._navigation_goals import _water_crossing_span
from .navigation import BoxGoal, FootGoal, XZGoal, NavigationPlan, NearXZGoal, _HORIZONTAL_STEPS


def shelf_exit(frontier, limit):
    search, graph = frontier.search, frontier.prefix_graph
    if (not search.outside_window or not isinstance(search.goal.goal, NearXZGoal)
            or not graph.rules.prefer_feasible_ordinary or graph.blocks._protocol != 2259
            or not graph.permits_shallow_arrival() or search.wading_start or search.stance is not True
            or search.window.handoffs is not None or search.window.preferred_handoffs
            or search.launch.entry_edge is not None or search.moves.water_penalty):
        return
    terrain = graph.blocks.terrain
    metric = search.distance_to_goal
    radius = graph.rules.search_radius
    axes = search.goal_bounds.axial_exits(graph.origin, radius)
    credit = search.expanded + search.exit_credit(search.expanded)
    if not axes or credit <= search.expanded:
        return
    banks = yield from frontier.ranked_exits()
    if banks is None:
        return search.budget_result()
    best = None
    for bank in banks:
        yield from search.pause()
        if search.timed_out():
            return search.budget_result()
        x, _, z = bank
        # A point extent admits only straight entries, never a bent terminal lane.
        for stop, span in terrain.shallow_targets(bank, (x, x, z, z), _HORIZONTAL_STEPS):
            if search.expanded >= credit:
                break
            if (not graph.in_bounds(stop) or metric(stop) >= limit or stop in search.window.window_origins
                    or terrain.still_water(stop) is not True):
                continue
            yield from search.pause()
            if search.timed_out():
                return search.budget_result()
            search.expanded += 1
            if graph.shallow_arrival(bank, stop, entry=True) is not True:
                continue
            shifted = graph._with_origin(stop)
            for dx, dz in axes:
                for step in range(1, radius):
                    dry = stop[0] + dx * step, stop[1] + 1, stop[2] + dz * step
                    if terrain.still_water((dry[0], stop[1], dry[2])) is True:
                        continue
                    if (metric(dry) < metric(stop) and not graph.in_bounds(dry)
                            and shifted.edge(stop, dry) is True):
                        cost = frontier.ranks[bank].cost + search.moves.down + (span - 1) * search.moves.walk
                        candidate = metric(dry), cost, bank, stop, dry
                        if best is None or candidate < best:
                            best = candidate
                    break
        if search.expanded >= credit:
            break
    if best is not None:
        _, cost, bank, stop, dry = best
        nodes, _, _, turns = yield from search.route_to(bank, frontier.previous)
        return NavigationPlan(*search.args, "partial", nodes + (stop,), cost=cost,
                              expanded=search.expanded, water_turns=turns, shelf_exit=dry)


def ice_exit(frontier, limit):
    """Before exiting sideways, check a second crossing clipped by this window."""
    search, graph = frontier.search, frontier.prefix_graph
    if (not graph.allow_water or search.start != graph.origin
            or not isinstance(search.goal.goal, NearXZGoal) or graph.blocks._protocol != 2259
            or not graph.permits_shallow_arrival() or search.wading_start
            or search.launch.entry_edge is not None or search.moves.water_penalty
            or search.window.handoffs is not None or search.window.preferred_handoffs
            or not graph.rules.prefer_feasible_ordinary or any(r.extra_cost for r in graph.rules.step_regions)
            or not all(map(graph.blocks.terrain.ice_stance, search.partial[0]))):
        return
    ox, _, oz = graph.origin
    radius = graph.rules.search_radius
    axes = search.goal_bounds.axial_exits(graph.origin, radius)
    x, _, z = search.partial[0][-1]
    if not axes or any((x - ox) * dx + (z - oz) * dz >= radius for dx, dz in axes):
        return
    credit = search.expanded + search.exit_credit(search.expanded)
    terrain = graph.blocks.terrain
    metric = search.distance_to_goal
    children = {}
    islands = []
    for cell, parent in frontier.previous.items():
        yield from search.pause()
        if search.timed_out():
            return search.budget_result()
        if parent is None or parent[1] != cell[1]:
            continue
        span = abs(parent[0] - cell[0]) + abs(parent[2] - cell[2])
        if span == 1:
            children.setdefault(parent, []).append(cell)
        elif (4 <= span <= 16 and (parent[0] == cell[0] or parent[2] == cell[2])
              and cell not in search.window.window_origins and metric(cell) < metric(graph.origin)
              and terrain.ice_stance(cell) and terrain.ice_stance(parent)):
            islands.append(cell)
    for landing in islands:
        shifted = graph._with_origin(landing)
        pending = [landing]
        while pending:
            if search.expanded >= credit:
                return
            yield from search.pause()
            if search.timed_out():
                return search.budget_result()
            bank = pending.pop()
            search.expanded += 1
            if not shifted.in_bounds(bank) or not terrain.ice_stance(bank):
                continue
            pending.extend(children.get(bank, ()))
            for dx, dz in axes:
                for stop, _, _ in frontier.direction_moves(shifted, bank, dx, dz):
                    sx, _, sz = stop
                    if (stop[1] == bank[1] and abs(sx - bank[0]) + abs(sz - bank[2]) >= 4
                            and (sx - ox) * dx + (sz - oz) * dz > radius and metric(stop) < limit
                            and terrain.ice_stance(stop) and stop not in search.window.window_origins
                            and search.walk_edge(shifted, bank, stop, first=False) is True):
                        yield from frontier.partial_route(landing, frontier.ranks[landing].cost)
                        return


def ice_finish(frontier, limit, banks):
    """Stop at a verified bank if shifting there reveals a final straight swim."""
    search, graph = frontier.search, frontier.prefix_graph
    if (not graph.permits_shallow_arrival() or graph.blocks._protocol != 2259
            or not graph.rules.prefer_feasible_ordinary or search.start != graph.origin
            or not isinstance(search.goal.goal, NearXZGoal) or search.wading_start
            or search.launch.entry_edge is not None or search.moves.water_penalty
            or search.window.preferred_handoffs or any(r.extra_cost for r in graph.rules.step_regions)):
        return
    radius = graph.rules.search_radius
    gx, gz = search.goal.goal.position
    ox, _, oz = graph.origin
    reach = search.goal.goal.radius
    if max(abs(ox - gx), abs(oz - gz)) > 2 * radius + reach:
        return
    terrain = graph.blocks.terrain
    credit = search.expanded + search.exit_credit(search.expanded)
    best = None
    for bank in banks:
        yield from search.pause()
        if search.timed_out():
            return search.budget_result()
        rank = frontier.ranks[bank]
        x, y, z = bank
        if (min(abs(x - gx), abs(z - gz)) > reach or bank in search.window.window_origins
                or search.distance_to_goal(bank) >= limit or not terrain.ice_stance(bank)):
            continue
        if search.expanded >= credit:
            break
        search.expanded += 1
        for dx, dz in search.goal_bounds.axial_exits(bank, 1):
            span = terrain.water_surface_extent(bank, dx, dz, radius)
            if span is None or not 4 <= span <= 16:
                continue
            stop = x + dx * span, y, z + dz * span
            if (stop in search.window.window_origins or not search.goal.goal._contains_column((stop[0], stop[2]))
                    or not terrain.ice_stance(stop) or not graph._window_clips_edge(bank, stop, dx, dz)):
                continue
            shifted = graph._with_origin(bank)
            if search.walk_edge(shifted, bank, stop, first=False) is True:
                candidate = rank.cost + span * search.moves.walk, bank
                if best is None or candidate < best:
                    best = candidate
    if best is not None:
        bank = best[1]
        nodes, _, _, turns = yield from search.route_to(bank, frontier.previous)
        return NavigationPlan(*search.args, "partial", nodes, cost=frontier.ranks[bank].cost,
                              expanded=search.expanded, water_turns=turns)


def feasible_crossing(search):
    """Probe an observed crossing that ends at the requested goal."""
    graph, rules = search.graph, search.graph.rules
    if (not search.water or not rules.prefer_feasible_ordinary or search.moves.water_penalty
            or rules.max_digs != 0 or rules.max_placements != 0 or search.can_use_passages
            or search.prove_across_windows or search.exit_axes or not search.goal_in_window
            or search.stance is not True or search.wading_start or search.launch.entry_edge is not None
            or not isinstance(search.destination, (FootGoal, XZGoal, NearXZGoal, BoxGoal))):
        return
    if isinstance(search.destination, NearXZGoal) and not rules.step_regions:
        x, z = search.destination.position
        bank = x, search.start[1], z
        span = _water_crossing_span(search.start, bank)
        if (span and x != search.start[0] and z != search.start[2] and graph.in_bounds(bank)
                and graph.blocks.terrain.ice_stance(bank)):
            yield from search.pause()
            if search.exhausted():
                return search.budget_result()
            search.expanded += 1
            if search.walk_edge(graph, search.start, bank, first=True) is True:
                shore = graph._water_shore(search.start, bank, span)
                matches, faces = graph.check_goal(search.goal, bank)
                if search.timed_out():
                    return search.budget_result()
                if matches is True and shore and shore.bend:
                    return NavigationPlan(*search.args, "found", (search.start, bank), faces,
                                          span * search.moves.walk, search.expanded,
                                          water_turns=((search.start, shore.bend.corner, bank),))
    # Leave the start and any dry step before the water to the regular
    # search. The enclosing columns can suggest a direction, never arrival.
    axes = search.goal_bounds.axial_exits(search.start, 1)
    if len(axes) != 1:
        return
    yield from search.pause()
    if search.exhausted():
        return search.budget_result()
    dx, dz = axes[0]
    x, y, z = search.start
    limit = rules.search_radius + dx * (graph.origin[0] - x) + dz * (graph.origin[2] - z)
    span = graph.blocks.terrain.water_surface_extent(search.start, dx, dz, limit)
    if span is None or span < 4:
        return
    bank = x + dx * span, y, z + dz * span
    matches, faces = graph.check_goal(search.goal, bank)
    if matches is not True:
        return
    # This is one normal graph edge. Air, geometry, braking space,
    # entry deferrals and the live time reserve all apply.
    search.expanded += 1
    edge = search.walk_edge(graph, search.start, bank, first=True)
    if search.timed_out():
        return search.budget_result()
    if edge is True:
        return NavigationPlan(*search.args, "found", (search.start, bank), faces,
                              span * search.moves.walk, search.expanded)
