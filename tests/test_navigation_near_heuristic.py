"""Bounded search still respects the inclusive NearXZ match."""
from types import SimpleNamespace
from unittest import TestCase

from endpilot.navigation import NavigationRules, NearXZGoal, _GoalState, _StandingGraph


class FlatGraph(_StandingGraph):
    def tread_kind(self, cell):
        return None

    def walk_stance(self, cell):
        return cell[1] == 0

    def edge(self, source, destination, **kwargs):
        return self.in_bounds(destination) and destination[1] == 0


class NearHeuristic(TestCase):
    def test_near_keeps_optimal_flat_endpoint_within_expansion_budget(self):
        start = (0, 0, 0)
        goal = NearXZGoal((8, 0), 1)
        rules = NavigationRules(max_digs=0, max_placements=0, allow_swimming=False)
        graph = FlatGraph(SimpleNamespace(dimension_id=0, _protocol=2225), start, rules, allow_vertical=False)
        plan = graph.plan(start, _GoalState(goal), limit=12)
        self.assertEqual((plan.status, plan.cost, plan.nodes[-1:]), ("found", 7, ((7, 0, 0),)))
