"""Verify reversible turns before recentering a walking search."""

from itertools import pairwise

from .navigation import NavigationPlan, NearXZGoal, XZGoal


def advance_side_exit(search, plan):
    """Continue a reversible walk along a side before shifting the window."""
    graph = search.graph
    if len(search.exit_axes) != 1 or not isinstance(plan.goal, (NearXZGoal, XZGoal)):
        return plan
    # Only one axis puts the entire target outside the window. Following
    # that axis toward the corner strictly decreases the distance.
    dx, dz = search.exit_axes[0]
    ox, _, oz = graph.origin
    x, _, z = plan.endpoint
    radius = graph.rules.search_radius
    used = search.launch.used_ascents
    if (abs((x - ox) * dz - (z - oz) * dx) != radius
            or search.water and not graph.dry_window_exit(plan.endpoint, used)):
        return plan
    remaining = radius - (x - ox) * dx - (z - oz) * dz
    nodes, cost = list(plan.nodes), plan.cost
    # Charge each column we probe, including a failed final step.
    for _ in range(min(remaining, search.exit_credit(search.expanded))):
        yield from search.pause()
        if search.timed_out():
            return search.budget_result()
        search.expanded += 1
        source = nodes[-1]
        x, y, z = source
        for dy in ((0, 1, -1) if graph.allow_vertical else (0,)):
            step = x + dx, y + dy, z + dz
            if (not graph.in_bounds(step) or step in plan.nodes or not search.advancing_cell(step)
                    or (source, step) in used or (step, source) in used
                    or not graph.blocks.terrain.cruise_stance(step)
                    or search.walk_edge(graph, source, step, first=False) is not True
                    or search.walk_edge(graph, step, source, first=False) is not True
                    or not graph.dry_window_exit(step, used)):
                continue
            nodes.append(step)
            cost += search.ordinary_cost(source, step)
            break
        else:
            break
    if search.timed_out():
        return search.budget_result()
    return NavigationPlan(*search.args, "partial", tuple(nodes), cost=cost, expanded=search.expanded)


def clipped_goal_turn(search, previous, depths):
    """Verify one cheap prefix when only part of the goal lies in view."""
    graph = search.graph
    origins = search.window.window_origins
    goal = search.destination
    if (not isinstance(goal, NearXZGoal) or search.start != graph.origin
            or not origins or len(origins) < 2 or search.window.handoffs is not None
            or search.launch.entry_edge is not None or search.launch.defer_walk_edge is not None
            or any(region.extra_cost for region in graph.rules.step_regions)):
        return
    radius = graph.rules.search_radius
    x, z = goal.position
    ox, _, oz = graph.origin
    if max(abs(x - ox), abs(z - oz)) <= radius:
        return
    metric = graph._window_metric(search.goal, static_progress=True)
    if metric is None:
        return
    limit = search.expanded + search.exit_credit(search.expanded)
    # Only use a predecessor already seen by the cheap search. The
    # chosen window must include the center and improve on this origin.
    turn = min((c for c in previous if c not in origins and
                max(abs(c[0] - x), abs(c[2] - z)) <= radius),
               key=lambda c: (depths[c], metric(c)), default=None)
    if turn is None or metric(turn) >= metric(graph.origin):
        return
    path = [turn]
    while path[-1] != search.start:
        path.append(previous[path[-1]])
    prefix = tuple(reversed(path))
    if (len(prefix) + search.expanded > limit or not origins.isdisjoint(prefix[1:])
            or not graph.dry_steps(prefix, level=False)):
        return
    cost = 0
    for a, b in pairwise(prefix):
        yield from search.pause()
        if search.timed_out():
            return search.budget_result()
        search.expanded += 1
        if search.walk_edge(graph, a, b, first=a == search.start) is not True:
            return
        cost += search.ordinary_cost(a, b)
    if (yield from search.opens_window(prefix, limit=limit)) and not search.timed_out():
        return NavigationPlan(*search.args, "partial", prefix, cost=cost, expanded=search.expanded)


class DetourFrontier:
    """Prefer new stances without merging the windows that reached them."""

    def __init__(self, search, weight, turn):
        self.search = search
        self.turn = turn
        self.extra_weight = weight - 1
        self.diameter_cost = 4 * search.graph.rules.search_radius * search.moves.walk
        self.costs = {}
        self.pending = None
        # A dry proof has no water, edits or passage changes. For a fixed
        # distant goal the only other possible result is an outward turn.
        self.reads = search.graph.blocks._collect_navigation_reads
        if (turn is not None and self.reads is not None and isinstance(search.goal.goal, NearXZGoal)
                and search.graph.rules.search_radius >= 2 and not search.wading_start):
            self.pending = {search.start}

    def delay(self, cell, cost, priority, estimate):
        best = self.costs.get(cell)
        self.checking = self.pending is not None and best is None
        if self.checking:
            # A different origin at a settled cell can justify a turn.
            if self.turn.outward(cell):
                self.pending = None
                self.checking = False
            else:
                self.pending.discard(cell)
        if best is None or cost < best:
            self.costs[cell] = cost
        elif priority[0] == cost + estimate(cell):
            score, tie, serial = priority
            # Move g + w*h toward w*(g + h) once. Cap the adjustment
            # at one corner-to-corner walk so repeats remain eligible.
            progress = self.search.window.detour_progress
            penalty = (self.diameter_cost if progress is not None and progress.favor_unseen
                       else min(cost, self.diameter_cost))
            return score + self.extra_weight * penalty, tie, serial

    def observe(self, node, target, edge, clipped):
        if target in self.costs or target in self.pending:
            return
        # The same dry candidates are generated at every origin. Include
        # every destination a different window or a return to the launch
        # cell could admit, even if this particular path cannot reach it.
        source, graph = node.cell, node.graph
        if edge is True or ((clipped or node.is_start)
                            and graph._with_origin(source).edge(source, target, bounded=False) is True):
            self.pending.add(target)
            return
        x, y, z = target
        dx, dz = x - source[0], z - source[2]
        if graph.allow_short_descent and y == source[1] - 1 and abs(dx) + abs(dz) == 1:
            # Clipping the runout can select a different, compact stop.
            r = graph.rules.search_radius
            boundary = graph._with_origin((x - r * dx, source[1], z - r * dz))
            if boundary.edge(source, target) is True:
                self.pending.add(target)

    def exhausted(self):
        # Only finish a proof already known to be inconclusive. Do not
        # infer unreachability from missing observations.
        return (self.pending is not None and not self.pending and self.search.uncertain
                and self.reads is self.search.graph.blocks._collect_navigation_reads and self.reads.current)


class DetourTurn:
    """Keep one settled path as evidence. Never authorize its backwards handoff."""

    @classmethod
    def for_search(cls, search):
        rules = search.graph.rules
        if (search.window.preferred_handoffs or search.launch.entry_edge is not None
                or search.launch.defer_walk_edge is not None or search.graph.allow_parkour
                or rules._ordinary_steps_only or rules.max_digs != 0 or rules.max_placements != 0
                or not isinstance(search.goal.goal, (NearXZGoal, XZGoal))):
            return
        axes = search.goal_bounds.axial_exits(search.graph.origin, 2 * rules.search_radius)
        if axes:
            return cls(search, axes)

    def __init__(self, search, axes):
        self.search = search
        self.axes = axes
        self.best = None
        self.key = None

    def outward(self, cell):
        graph = self.search.graph
        x, _, z = cell
        ox, _, oz = graph.origin
        return any((x - ox) * dx + (z - oz) * dz > graph.rules.search_radius + 1 for dx, dz in self.axes)

    def ready(self, state, rank):
        search = self.search
        # The axial probe can publish only a complete route. Keep the
        # frontier's outward checks, but never stop it for a partial turn.
        if search.window.axial_probe:
            return False
        # Look for the leg back from a side excursion. Its center is in
        # the original window and it reaches beyond a shifted boundary.
        if search.graph.in_bounds(state[2]) and self.outward(state[0]):
            key = search.proof_metric(state[0]), rank.cost
            if self.key is None or key < self.key:
                self.key, self.best = key, state
        return self.best is not None and search.window.detour_progress.favor_unseen

    def approach(self, previous, closed):
        # No new states. Bound the walk through settled predecessors and
        # all geometry rechecks together, then resume the original queue.
        search = self.search
        checks = self._check(previous, closed)
        for _ in range(search.exit_credit(search.expanded)):
            yield from search.pause()
            if search.timed_out():
                return search.budget_result()
            try:
                next(checks)
            except StopIteration as done:
                return search.budget_result() if search.timed_out() else done.value

    def _check(self, previous, closed):
        search = self.search
        graph = search.graph
        origins = search.window.window_origins
        path = []
        state = self.best
        while state is not None:
            yield
            path.append(state[0])
            state = previous[state]
        path.reverse()
        occupied = set(path)
        if len(occupied) != len(path) or not origins.isdisjoint(path[1:]):
            return
        # Replace one step before the bend by its two side cells. Both
        # must already be settled in the original, unedited window.
        metric = search.proof_metric
        limit = min(search.proof_start_distance, metric(graph.origin))
        edits = self.best[1]
        for i, (p, q) in enumerate(pairwise(path)):
            yield
            if not graph.in_bounds(q) or not graph.dry_steps((p, q), level=False):
                break
            x, y, z = p
            dx, dz = q[0] - x, q[2] - z
            for sx, sz in ((dz, -dx), (-dz, dx)):
                for dy in (0, -1, 1):
                    a = x + sx, y + dy, z + sz
                    b = q[0] + sx, q[1] + dy, q[2] + sz
                    if (not occupied.isdisjoint((a, b)) or not origins.isdisjoint((a, b))
                            or (a, edits, graph.origin) not in closed or (b, edits, graph.origin) not in closed
                            or metric(b) >= limit or not graph.dry_steps((p, a, b), level=False)):
                        continue
                    prefix = (*path[:i + 1], a, b)
                    if (yield from self._opens(prefix, path[i + 1:])):
                        cost = sum(search.ordinary_cost(u, v) for u, v in pairwise(prefix))
                        return NavigationPlan(*search.args, "partial", prefix, cost=cost, expanded=search.expanded)

    def _opens(self, prefix, suffix):
        search = self.search
        graph = search.graph
        turn = prefix[-1]
        shifted = graph._with_origin(turn)
        used = search.launch.used_ascents
        for i, (a, b) in enumerate(pairwise(prefix)):
            yield
            if ((a, b) in used or (b, a) in used or shifted.edge(b, a) is not True
                    or search.walk_edge(graph, a, b, first=i == 0) is not True):
                return False
        # Recheck the connector and the original path in the shifted
        # window. Only a real outward step can justify this approach.
        for a, b in pairwise((turn, *suffix)):
            yield
            if (a, b) in used:
                return False
            if not shifted.in_bounds(b):
                dx, dz = b[0] - a[0], b[2] - a[2]
                return ((dx, dz) in self.axes and search.proof_metric(a) < search.proof_metric(turn)
                        and not graph.in_bounds(a) and graph.dry_steps((a, b), level=False)
                        and shifted._window_handoff_open(a, b, dx, dz))
            if shifted.edge(a, b) is not True:
                return False
        return False
