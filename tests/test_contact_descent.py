"""A current dry landing can lead to another observed axial step down."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal, NearXZGoal
from endpilot._movement_intent import ControlIntent, FrameIntent
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class ContactDescent(IsolatedAsyncioTestCase):
    async def settled_course(self, veto, *, detour=False):
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("Descent", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        b = bot.protocol.binding
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        for x in range(1, 8):
            for z in range(-1, 4 if detour else 2):
                for y in range(62, 66):
                    put_block(blocks, (x, y, z, 0), stone if y <= 65 - min(x, 3) else air)
                    put_block(blocks, (x, y, z, 1), air)

        if detour:
            # The wall ends one cell beyond the first search window.
            actor._navigation_air_supply = lambda: 300
            for x in range(-5, 4):
                for y in range(63, 70):
                    put_block(blocks, (x, y, 1, 0), stone)

        def airborne(x, y):
            actor._on_packet(bot.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                tick=actor._tick - 1, on_ground=False, pos=b.Vec3(x=x, y=y, z=.5),
                pos_delta=b.Vec3(x=0., y=-.4475, z=0.))))

        packets, landings = [], []

        async def send(packet, before_send=None):
            if landings and veto == "handoff":
                put_block(blocks, (2, 63, 0, 0), air)
            if before_send:
                before_send()
            packets.append(packet)

        def observe(event):
            if event.kind == "transition_completed":
                landings.append(len(packets))
                if veto == "source":
                    put_block(blocks, (1, 64, 0, 0), air)
                if veto == "exit":
                    put_block(blocks, (4, 63, 1, 0), stone)
                if veto == "correction":
                    airborne(1.47, 66.8)

        actor._send_typed_input = send
        actor._tick = 7
        airborne(.5, 68.48)
        for _ in range(12):
            await actor._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True)))
        self.assertIs(actor.state.on_ground, False)
        return bot, packets, landings, observe

    async def test_airborne_report_followed_by_three_settled_steps_on_one_plan(self):
        for veto in (None, "guard", "source", "handoff", "correction"):
            with self.subTest(veto=veto):
                bot, packets, landings, observe = await self.settled_course(veto)
                plans = []
                goal = FootGoal((4, 63, 0))
                rules = replace(RULES, vertical_radius=3, prefer_feasible_ordinary=True)
                plan = bot.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.nodes, ((0, 66, 0), (1, 65, 0), (2, 64, 0), (3, 63, 0), (4, 63, 0)))
                result = await bot.navigate(
                    goal, rules=replace(rules, max_expansions=plan.expanded), ticks=112, timeout=8,
                    on_plan=plans.append, on_event=observe, route_guard=lambda _: not (veto == "guard" and landings))
                self.assertEqual(len(plans), 1)
                self.assertEqual(result.expanded, plan.expanded)
                self.assertEqual(result.arrived, veto is None, result)
                if veto is None:
                    self.assertEqual(len(landings), 3)
                    self.assertFalse(result.input_release_unconfirmed)
                    self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                else:
                    self.assertEqual(landings, [len(packets)])
                    if veto == "guard":
                        self.assertEqual(result.status, "stopped")

    async def test_descent_requires_current_detour_through_the_next_window(self):
        goal = NearXZGoal((3, 2), 0)
        rules = replace(RULES, search_radius=3, vertical_radius=3, allow_swimming=True,
                        prefer_feasible_ordinary=True, max_expansions=150)
        for veto in (None, "exit"):
            with self.subTest(veto=veto):
                bot, packets, landings, observe = await self.settled_course(veto, detour=True)
                plans = []
                result = await bot.navigate(goal, rules=rules, ticks=112, timeout=10,
                                            on_plan=plans.append, on_event=observe)
                self.assertEqual(plans[0].nodes, ((0, 66, 0), (1, 65, 0), (2, 64, 0), (3, 63, 0)))
                self.assertFalse(result.input_release_unconfirmed)
                if veto is None:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual([p.status for p in plans], ["partial", "found"])
                    self.assertEqual(plans[1].nodes[0], plans[0].endpoint)
                    self.assertEqual(len(landings), 3)
                else:
                    self.assertFalse(result.arrived)
                    self.assertEqual(landings, [len(packets)])
