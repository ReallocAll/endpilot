"""Candidate geometry and movement prices shared by search and path reuse."""

from fractions import Fraction

from .navigation import (
    _ENTRY_STEPS, _HORIZONTAL_STEPS, _LOWER_SLAB_STRIDES,
    _PARKOUR_STRIDE, _PARKOUR_VERTICAL_COST, _WATER_SPANS,
)
from .simulation import _LEDGE_DROP_HEIGHTS
from .stair_motion import is_stair_ascent


class MoveSet:
    """One launch's candidate steps. Terrain and collision checks stay on the graph."""

    def __init__(self, graph, *, offset_tread, dig_ticks, axial=False):
        costs = graph.rules.costs
        self.walk = walk = Fraction(costs.walk)
        self.water_penalty = Fraction(costs.water_penalty)
        self.up = up = Fraction(costs.up)
        self.down = down = Fraction(costs.down)
        self.place = Fraction(costs.place)
        self.dig = Fraction(costs.dig)
        self.dig_tick = Fraction(costs.dig_tick)
        self.dig_ticks = dig_ticks
        self.adjacent = {0: walk, 1: up, -1: down}
        self.directions = _ENTRY_STEPS if graph.allow_short_descent else _HORIZONTAL_STEPS
        self.diagonal = ((-1, 1, down + walk),)
        self.diagonal_entry = ((0, 1, 2 * walk),) + self.diagonal
        if graph.permits_diagonal_rise():
            self.diagonal += ((1, 1, up + walk),)
        if offset_tread:
            self.diagonal_entry += ((1, 1, up + walk),)

        # Preserve proposal order. A dry region constraint cannot authorize
        # a long stride, vertical shaft, ladder approach or compound drop.
        self.ordinary = graph.rules._ordinary_steps_only
        steps = [(dy, 1, cost) for dy, cost in self.adjacent.items()]
        if graph.allow_gap and not self.ordinary:
            steps.append((0, 2, 2 * walk))
        self.entry = tuple(steps)
        self.ledges = ()
        if not self.ordinary:
            if graph.allow_lower_slab_lane:
                steps.extend((0, span, span * walk) for span in _LOWER_SLAB_STRIDES)
            self.ledges = tuple((-height, 1, height * down) for height in _LEDGE_DROP_HEIGHTS
                                if graph.permits_ledge(height))
            steps.extend(self.ledges)
            if graph.allow_gap and graph.allow_vertical:
                for dy, span in ((1, 2), (2, 3), (-2, 3), (-1, 2)):
                    vertical = dy * up if dy > 0 else -dy * down
                    steps.append((dy, span, max(span * walk, walk + vertical)))
            if graph.allow_water:
                steps.extend((0, span, span * walk) for span in _WATER_SPANS)
        if axial:
            # Use only adjacent steps and ledges, keeping the same collision
            # checks and prices. No ladder, gap or diagonal launch proposals.
            self.ordinary = True
            self.directions = _HORIZONTAL_STEPS
            self.entry = tuple((dy, 1, cost) for dy, cost in self.adjacent.items()) + self.ledges
            steps = self.entry
        self.steps = tuple(steps)
        self.level_spans = frozenset(span for dy, span, _ in steps if dy == 0)

    @staticmethod
    def tower_edges(edits):
        return {(edit.stance, landing) for edit in edits if (landing := edit._tower_landing) is not None}

    def dry_price(self, graph, source, destination):
        """Price a fixed dry stride from the same candidates offered to search."""
        dx = abs(destination[0] - source[0])
        dz = abs(destination[2] - source[2])
        dy = destination[1] - source[1]
        span = dx + dz
        if dx and dz:
            return None
        if span == 1 and dy in self.adjacent:
            return self.price_landing(graph, source, destination, self.adjacent[dy])
        # Only a straight jump has a complete runway and landing proof
        # recoverable from one edge. Momentum chains need more than nodes.
        if span == _PARKOUR_STRIDE and not dy and graph.parkour_edge(source, destination) is True:
            return span * self.walk
        return next((cost for rise, stride, cost in self.entry + self.ledges
                     if rise == dy and stride == span), None)

    def edit_price(self, action):
        if action.kind == "place":
            return self.place
        if self.dig_ticks is None or not self.dig_tick:
            return self.dig
        ticks = self.dig_ticks(action.position)
        return self.dig if ticks is None else self.dig + self.dig_tick * ticks

    def tower_price(self, actions):
        return self.up + sum(self.edit_price(action) for action in actions)

    def for_pass(self, graph):
        if graph.allow_parkour and _PARKOUR_STRIDE not in self.level_spans:
            return (*self.steps, (0, _PARKOUR_STRIDE, _PARKOUR_STRIDE * self.walk))
        return self.steps

    def water_steps(self, strides, span):
        """Price proposals from an observed wet approach, without proving the bank twice."""
        rate = self.walk + self.water_penalty
        if span >= 4 and span not in self.level_spans:
            return (*strides, (0, span, span * rate))
        if not self.water_penalty:
            return strides
        # Water in the first or second column excludes dry slab lanes and
        # straight runways. A clipped scan (-1) can still have a fixed
        # crossing after recentering. The graph validates each actual edge.
        return tuple((dy, width, width * rate if dy == 0 and width >= 4 and span in (-1, width) else cost)
                     for dy, width, cost in strides)

    def local_steps(self, diagonal, entering):
        if diagonal:
            return self.diagonal_entry if entering else self.diagonal
        return self.entry

    @staticmethod
    def price_landing(graph, source, destination, cost):
        """Price the rise or drop and settling time against a level parkour chain."""
        dy = destination[1] - source[1]
        if (graph._parkour_chains is not None and dy in _PARKOUR_VERTICAL_COST
                and not graph.uses_tread(source, destination)
                and not is_stair_ascent(source, destination) and not is_stair_ascent(destination, source)):
            return cost * _PARKOUR_VERTICAL_COST[dy]
        return cost
