"""Small result contracts over the existing owned dynamic navigation entry."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_navigation_dry_contract as stock
from endpilot import NavigationPlanFailure, NavigationResult


class PlanFailureContracts(IsolatedAsyncioTestCase):
    async def navigate(self, *, terrain=None, ticks=400):
        bot, wire, _, _, goal = await stock.OwnedDrySessionContracts.make_bot(
            self, dynamic_goal=(5, 35), dynamic_columns=((0, 0), (0, 1), (0, 2)))
        protocol, b = bot.protocol, bot.protocol.binding
        clock = stock._VirtualInputClock()
        cutoff = 0

        async def on_send(packet):
            nonlocal cutoff
            if type(packet) is b.SubChunkRequestPacket:
                query = bot._owned_dry_session._query
                wire.emit(stock.dry_reply(protocol, SimpleNamespace(query=query, start=(3, 84, 3)),
                                          **(terrain if not cutoff and terrain else {})))
                cutoff += 1

        wire.on_send = on_send
        with (patch.object(bot._session, "clock", clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
              patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
            result = await bot.navigate(goal, ticks=ticks, timeout=30)
        actual_frames = [packet for packet in wire.sent if type(packet) is b.PlayerAuthInputPacket]
        self.assertEqual(len(actual_frames), result.frames)
        return result, cutoff

    async def test_missing_opening_support_is_not_a_reported_block(self):
        result, reads = await self.navigate(terrain={"actor": (3, 83, 3)})
        self.assertEqual((result.reason, result.frames, reads), ("frontier_geometry_unproven", 0, 1))
        self.assertEqual(result.plan_failure, NavigationPlanFailure(
            0, "opening_stance", "missing_observation", "support"))

    async def test_observed_opening_support_blocker(self):
        result, reads = await self.navigate(terrain={"missing_floor": (3, 83, 3)})
        self.assertEqual((result.reason, result.frames, reads), ("frontier_geometry_unproven", 0, 1))
        self.assertEqual(result.plan_failure, NavigationPlanFailure(
            0, "opening_stance", "stance_blocked", "support", (3, 83, 3)))

    async def test_complete_observed_window_without_a_route(self):
        wall = {(x, y, 6) for x in range(-1, 8) for y in range(84, 88)}
        wall |= {(x, y, 14) for x in range(-1, 8) if x != 3 for y in range(84, 88)}
        result, reads = await self.navigate(terrain={"extra_obstacles": wall})
        self.assertEqual((result.reason, result.frames, reads), ("frontier_geometry_unproven", 0, 1))
        self.assertEqual(result.plan_failure, NavigationPlanFailure(
            0, "frontier_search", "no_route_in_observed_window"))

    async def test_motion_refusal_after_geometric_candidate(self):
        result, reads = await self.navigate(ticks=6)
        self.assertEqual((result.frames, reads), (0, 1))
        self.assertEqual(result.reason, "frontier_candidate_budget")
        self.assertEqual(result.plan_failure, NavigationPlanFailure(
            0, "motion_compile", "candidate_refused"))

    async def test_success_does_not_report_a_failed_candidate(self):
        result, reads = await self.navigate()
        self.assertEqual((result.reason, result.frames, reads, result.plan_failure),
                         ("effect_unobserved", 182, 3, None))
        self.assertEqual(result, NavigationResult("unknown", 182, reason="effect_unobserved"))
