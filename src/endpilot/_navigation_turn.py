"""A reversible turn inside the current window of a stalled dry detour."""

from itertools import pairwise

from .navigation import NavigationPlan, NearXZGoal, XZGoal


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

    def ready(self, state, rank):
        search = self.search
        # Look for the leg back from a side excursion. Its center is in
        # the original window and it reaches beyond a shifted boundary.
        x, _, z = state[0]
        ox, _, oz = search.graph.origin
        if search.graph.in_bounds(state[2]) and any(
                (x - ox) * dx + (z - oz) * dz > search.graph.rules.search_radius + 1
                for dx, dz in self.axes):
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
