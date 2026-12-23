"""A bounded dry bank detour in an already-signed opening, not a native test."""

from unittest import TestCase
from unittest.mock import patch

from endpilot._navigation_frontier import initial_frontier, propose_frontier
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot._navigation_sections import SectionQuery

from test_navigation_frontier import air, p, publication, stone


class OpeningSideRingContracts(TestCase):
    def test_complete_side_halo_permits_bounded_bypass_without_new_wire_scope(self):
        ready = (0.5, 65.62001037597656, 0.5)
        goal = (13, -32)
        look = (0., 0.)
        opening = initial_frontier(ready, look, goal)
        expanded = opening.query
        ordinary = SectionQuery(frozenset(pos for pos in expanded.owners if abs(pos[0]) <= 3))
        self.assertEqual(expanded.keys, ordinary.keys)
        self.assertEqual(p.encode(expanded.packet(p)), p.encode(ordinary.packet(p)))
        self.assertEqual(len(expanded.owners - ordinary.owners), 144)
        self.assertTrue(opening.required_owners <= ordinary.owners)
        proposed_side_cells = expanded.owners - ordinary.owners
        self.assertEqual({pos[0] for pos in proposed_side_cells}, {-4, 4})
        self.assertEqual({pos[1] for pos in proposed_side_cells}, {63, 64, 65, 66})

        # A high barrier blocks the narrow strip, but a provable open bank
        # goes around its west edge. The wall is never treated as air/support.
        rows = {pos: (stone if pos[1] < 64 or
                      (pos[0] >= -2 and -5 <= pos[2] <= -2) else air, None)
                for pos in expanded.owners}
        pub = publication([(x, z) for x in (-1, 0) for z in (-2, -1, 0)])

        def propose(query, observed, allows=pub.allows):
            return propose_frontier(
                observed, (query,), allows, goal, opening.start, ready, look,
                visited=frozenset(), budget=DryWorkBudget(), remaining_frames=400,
                remaining_ns=29_000_000_000)

        narrow = {pos: rows[pos] for pos in ordinary.owners}
        with self.assertRaisesRegex(NoDryRoute, "frontier_geometry_unproven"):
            propose(ordinary, narrow)
        with self.assertRaisesRegex(NoDryRoute, "frontier_geometry_unproven"):
            propose(expanded, narrow)  # reservation does not invent a missing row
        # No request/continuation proposal without confirmed publication.
        with self.assertRaises(NoDryRoute):
            propose(expanded, rows, publication([(x, z) for x in (-1, 0)
                                                 for z in (-1, 0)]).allows)

        proposal = propose(expanded, rows)
        self.assertIn(-3, {x for x, _, _ in proposal.route.cells})
        self.assertEqual({y for _, y, _ in proposal.route.cells}, {64})
        self.assertTrue(proposal.dependencies <= rows.keys())
        self.assertTrue(proposal.dependencies & proposed_side_cells)
        self.assertTrue(set(proposal.next_query.keys).isdisjoint(expanded.keys))
        self.assertLessEqual(len(expanded.owners | proposal.next_query.owners), 4096)
        self.assertEqual(proposal.frames[-1].delta, (0., 0., 0.))

    def test_incumbent_priority_and_shared_candidate_limit(self):
        opening = initial_frontier((.5, 85.62001037597656, .5), (0., 0.), (5, 35))
        expanded = opening.query
        ordinary = SectionQuery(frozenset(pos for pos in expanded.owners if abs(pos[0]) <= 3))
        fringe = expanded.owners - ordinary.owners
        pub = publication([(x, z) for x in (-1, 0) for z in (-1, 0, 1, 2)])
        rows = {pos:(stone if pos[1] < 84 else air, None) for pos in expanded.owners}

        def propose(query, seen):
            return propose_frontier(
                seen, (query,), pub.allows, (5, 35), opening.start,
                (.5, 85.62001037597656, .5), (0., 0.), visited=frozenset(),
                budget=DryWorkBudget(), remaining_frames=400, remaining_ns=29_000_000_000)

        primary = {pos: rows[pos] for pos in ordinary.owners}
        baseline = propose(ordinary, primary)
        widened = propose(expanded, rows)
        self.assertEqual((widened.route, widened.frames, widened.next_query),
                         (baseline.route, baseline.frames, baseline.next_query))
        self.assertFalse(widened.dependencies & fringe)

        # The observed views do not each get their own eight A* searches.
        tried = []
        def no_route(view, *args, **kwargs):
            tried.append((len(view),len(args),kwargs["work_budget"]))
            raise NoDryRoute("ordinary_plan_unavailable")

        with patch("endpilot._navigation_frontier.dry_route_candidates", no_route):
            with self.assertRaisesRegex(NoDryRoute, "frontier_candidate_budget"):
                propose(expanded, rows)
        self.assertEqual(len(tried), 8)
        self.assertEqual({count for count, _, _ in tried},{len(primary),len(rows)})
        self.assertEqual(len({id(budget) for _, _, budget in tried}),1)
