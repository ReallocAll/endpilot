"""The experimental frame budget is an upper bound, not a route-family selector."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot.navigation import FootGoal, NearXZGoal, XZGoal
from test_navigation_dry_contract import _VirtualInputClock, dry_reply
import test_navigation_dry_contract as stock


class OwnedFrameBudget(IsolatedAsyncioTestCase):
    async def run_local(self, goal, ticks, *, options=None):
        bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(
            self, public_experimental=True, **(options or {}))
        p, b = bot.protocol, bot.protocol.binding
        plan = DryActionPlan.from_opening((3.5, 85.62001037597656, 3.5), (0., 0.), goal)
        self.assertFalse(plan.stages)
        response = dry_reply(p, plan)
        limits = []
        original = DryActionPlan.compile

        def compile(action, *args, **kwargs):
            limits.append(kwargs["max_frames"])
            return original(action, *args, **kwargs)

        async def on_send(packet):
            if type(packet) is b.SubChunkRequestPacket:
                wire.emit(response)

        wire.on_send = on_send
        clock = _VirtualInputClock()
        with (patch.object(bot._session, "clock", clock),
              patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
              patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
              patch.object(DryActionPlan, "compile", new=compile)):
            result = await bot.navigate(goal, ticks=ticks, timeout=20)
        self.assertEqual((await bot.navigate(goal, ticks=ticks)).reason, "owned_navigation_retired")
        requests = [p.encode(q) for q in wire.sent if type(q) is b.SubChunkRequestPacket]
        inputs = [p.encode(q) for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
        await bot.close()
        return result, requests, inputs, limits

    async def test_larger_total_does_not_change_representable_local_program(self):
        for goal in (XZGoal((3, 6)), FootGoal((3, 84, 6)), NearXZGoal((3, 6), 1)):
            with self.subTest(goal=goal):
                baseline = await self.run_local(goal, 160)
                result, requests, inputs, limits = baseline
                self.assertEqual((result.status, result.reason, result.frames, result.stand_position),
                                 ("unknown", "effect_unobserved", 24, None))
                self.assertEqual((len(requests), len(inputs), limits), (1, 24, [160]))
                for ticks in (240, 400):
                    with self.subTest(ticks=ticks):
                        self.assertEqual(await self.run_local(goal, ticks), baseline)
        thorough = await self.run_local(XZGoal((3, 6)), 2**64 - 1)
        self.assertEqual(thorough, await self.run_local(XZGoal((3, 6)), 160))

    async def test_insufficient_local_budget_and_motion_cap_remain(self):
        result, reads, frames, limits = await self.run_local(XZGoal((3, 6)), 5)
        self.assertEqual((result.status, result.reason, result.frames, len(reads), frames, limits),
                         ("unknown", "input_budget", 0, 1, [], [5]))
        goal = XZGoal((22, 22))
        options = {"dynamic_goal": goal.position, "dynamic_columns": ((0, 0), (0, 1), (1, 0), (1, 1))}
        baseline = await self.run_local(goal, 160, options=options)
        result, reads, frames, limits = baseline
        self.assertEqual((result.status, result.reason, result.frames, len(reads), frames, limits),
                         ("unknown", "input_budget", 0, 1, [], [160]))
        self.assertEqual(await self.run_local(goal, 400, options=options), baseline)

    async def test_invalid_options_do_not_acquire_local_program(self):
        goal = XZGoal((3, 6))
        bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(self, public_experimental=True)
        b = bot.protocol.binding
        for ticks in (True, 4, 160.0, "240", -1, 2**64):
            with self.subTest(ticks=ticks):
                result = await bot.navigate(goal, ticks=ticks)
                self.assertEqual((result.status, result.reason, result.frames),
                                 ("unknown", "owned_navigation_options_unsupported", 0))
                self.assertIsNotNone(bot.navigation_start)
        for invalid_goal, reason in ((FootGoal((3, 90, 6)), "owned_navigation_options_unsupported"),
                                     (NearXZGoal((3, 4), 1), "near_goal_stance_unobserved")):
            result = await bot.navigate(invalid_goal, ticks=240)
            self.assertEqual((result.status, result.reason, result.frames), ("unknown", reason, 0))
            self.assertIsNotNone(bot.navigation_start)
        with self.assertRaisesRegex(ValueError, "navigation timeout must be positive and finite"):
            await bot.navigate(goal, ticks=240, timeout=0)
        self.assertIsNotNone(bot.navigation_start)
        self.assertFalse(any(type(q) in (b.SubChunkRequestPacket, b.PlayerAuthInputPacket) for q in wire.sent))
        await bot.close()
