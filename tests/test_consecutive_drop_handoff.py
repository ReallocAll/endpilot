"""A settled ordinary drop may lead into a proved two-level descent."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, FootGoal
from endpilot._route_action import NavigationRun
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, forget_block, put_block


class ConsecutiveDropHandoff(IsolatedAsyncioTestCase):
    async def test_next_drop_stays_bound_to_the_lower_supported_pose_and_runout(self):
        for ground in (None, True):
            for change in ("cancel", "runout", "airborne", "unknown_layer"):
                with self.subTest(ground=ground, change=change):
                    await self.observe_departure(ground, change)

    async def test_mixed_dry_floor_rechecks_runout_before_launch(self):
        await self.observe_departure(True, "ice", mixed=True)

    async def observe_departure(self, ground, change, *, mixed=False):
        actor, blocks = RegionNativeModel().fixture(2225)
        bot = Client("EndPilot", protocol=2225)
        bot._live.movement, bot._live.blocks = actor, blocks
        stone, = _hashes_for_name("minecraft:stone", protocol=2225)
        air, = _hashes_for_name("minecraft:air", protocol=2225)
        for x in range(-8, 12):
            for z in range(-8, 9):
                top = 65
                if -1 <= z <= 1:
                    if 1 <= x <= 3:
                        top -= x
                    elif 4 <= x <= 6:
                        top = 60
                for y in range(60, 66):
                    put_block(blocks, (x, y, z, 0), stone if y <= top else air)
                    put_block(blocks, (x, y, z, 1), air)
        if mixed:
            dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
            ice, = _hashes_for_name("minecraft:ice", protocol=2225)
            for x, y in ((3, 62), (4, 60), (6, 60)):
                for z in (-1, 0, 1):
                    put_block(blocks, (x, y, z, 0), dirt)
        actor._reports.observed_ground = ground
        original_pose = actor.position_observation
        rules = replace(RULES, vertical_radius=5, prefer_feasible_ordinary=True)
        departures = []
        handoffs = []
        dropping = False
        send_input = NavigationRun.send_input

        async def intercept(run, intent, **kwargs):
            nonlocal dropping
            target = intent.jump.landing_target
            if target is not None and target[0] == 61:
                dropping = True
                departures.append(actor.input_position)
                if change == "cancel":
                    actor._request_motion_stop(actor._active_done)
            try:
                return await send_input(run, intent, **kwargs)
            finally:
                dropping = False

        async def send(packet, before_send=None):
            if dropping:
                if change == "ice":
                    put_block(blocks, (6, 60, 0, 0), ice)
                elif change == "runout":
                    put_block(blocks, (6, 60, 0, 0), air)
                elif change == "airborne":
                    actor._reports.observed_ground = False
                elif change == "unknown_layer":
                    forget_block(blocks, (3, 62, 0, 1))
            if before_send:
                before_send()
            if dropping:
                handoffs.append(packet)

        with patch.object(actor, "_send_typed_input", side_effect=send), \
             patch.object(NavigationRun, "send_input", intercept):
            result = await bot.navigate(FootGoal((5, 61, 0)), rules=rules, ticks=120, timeout=5)
        self.assertEqual(len(departures), 1)
        self.assertAlmostEqual(departures[0][1] - 1.62, 63., delta=.001)
        self.assertIs(actor.position_observation, original_pose)
        self.assertEqual(handoffs, [])
        self.assertEqual(result.frames, 15)
        self.assertFalse(result.arrived)
        self.assertFalse(result.input_release_unconfirmed)
        if change in ("cancel", "runout"):
            self.assertAlmostEqual(bot.stationary_supported_feet()[1], 63., delta=.001)

    async def test_compact_drop_stops_inside_the_only_lower_cell(self):
        for protocol, depth, ground in ((2225, 1, True), (2259, 1, None), (2225, 2, True), (2259, 3, None)):
            with self.subTest(protocol=protocol, depth=depth):
                actor, blocks = RegionNativeModel().fixture(protocol)
                client = Client("EndPilot", protocol=protocol)
                client._live.movement, client._live.blocks = actor, blocks
                actor._reports.observed_ground = ground
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                stone, = _hashes_for_name("minecraft:stone", protocol=protocol)
                if depth == 1 and protocol == 2259:
                    stone, = _hashes_for_name("minecraft:oak_planks", protocol=protocol)
                    put_block(blocks, (0, 65, 0, 0), stone)
                floor = 66 - depth
                for y in range(floor - 1, 66):
                    put_block(blocks, (1, y, 0, 0), stone if y < floor else air)
                    put_block(blocks, (1, y, 0, 1), air)
                rules = replace(RULES, search_radius=1, vertical_radius=depth, max_ledge_drop=depth)
                goal = FootGoal((1, floor, 0))
                self.assertEqual(client.plan_navigation(goal, rules=rules).nodes, ((0, 66, 0), (1, floor, 0)))
                packets = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(actor.packets.protocol.decode(actor.packets.protocol.encode(packet)))

                with patch.object(actor, "_send_typed_input", send):
                    result = await client.navigate(goal, rules=rules, ticks=80, timeout=5)
                self.assertTrue(result.arrived, result)
                self.assertEqual(client.movement_state.velocity, (0., 0., 0.))
                self.assertAlmostEqual(client.feet_position[1], floor, places=4)
                self.assertLessEqual(max(p.pos.x for p in packets), 1.7)
                self.assertFalse(packets[-1].move.x or packets[-1].move.y)

    async def test_compact_drop_accepts_verified_dry_cover_only_at_the_feet(self):
        actor, blocks = RegionNativeModel().fixture()
        client = Client("Walker", protocol=2259)
        client._live.movement, client._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        mushroom, = _hashes_for_name("minecraft:red_mushroom", protocol=2259)
        torch = _hashes_for_name("minecraft:torch", protocol=2259)[0]
        water = _hashes_for_name("minecraft:water", protocol=2259)[0]
        for x in (1, 2, 3):
            for y in range(62, 66):
                put_block(blocks, (x, y, 0, 0), stone if y == 62 else air)
                put_block(blocks, (x, y, 0, 1), air)
        rules = replace(RULES, search_radius=1, vertical_radius=3, max_ledge_drop=3)
        landing = (1, 63, 0)
        goal = FootGoal(landing)
        put_block(blocks, (*landing, 0), torch)
        self.assertEqual(blocks.observed_block_collision_boxes(landing), ())
        self.assertFalse(client.plan_navigation(goal, rules=rules).nodes)
        put_block(blocks, (*landing, 0), mushroom)
        put_block(blocks, (1, 64, 0, 0), mushroom)
        self.assertFalse(client.plan_navigation(goal, rules=rules).nodes)
        put_block(blocks, (1, 64, 0, 0), air)
        forget_block(blocks, (*landing, 1))
        self.assertFalse(client.plan_navigation(goal, rules=rules).nodes)
        put_block(blocks, (*landing, 1), air)
        self.assertFalse(client.plan_navigation(goal, rules=replace(rules, max_ledge_drop=2)).nodes)
        self.assertEqual(client.plan_navigation(goal, rules=rules).nodes, ((0, 66, 0), landing))

        # Even with a full runway available, stop on the first lower
        # block. A liquid update before submission must veto the drop.
        rules = replace(rules, search_radius=3)
        for flooded in (True, False):
            packets = []

            async def send(packet, before_send=None):
                if flooded:
                    put_block(blocks, (*landing, 1), water)
                if before_send:
                    before_send()
                packets.append(packet)

            put_block(blocks, (*landing, 1), air)
            with patch.object(actor, "_send_typed_input", side_effect=send) as writer:
                result = await client.navigate(goal, rules=rules, ticks=60, timeout=5)
            writer.assert_awaited()
            self.assertFalse(result.input_release_unconfirmed)
            if flooded:
                self.assertFalse(result.arrived)
                self.assertFalse(packets)
            else:
                self.assertTrue(result.arrived, result)
                self.assertLessEqual(max(p.pos.x for p in packets), 1.7)
                self.assertEqual(client.movement_state.velocity, (0., 0., 0.))

    async def test_compact_descent_can_turn_within_the_original_search_budget(self):
        for depth, ground, obstruct in ((3, True, False), (2, None, False), (3, True, True)):
            with self.subTest(depth=depth, obstruct=obstruct):
                actor, blocks = RegionNativeModel().fixture()
                client = Client("Walker", protocol=2259)
                client._live.movement, client._live.blocks = actor, blocks
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                floor = 66 - depth
                for z in (0, 1):
                    for y in range(floor - 1, 66):
                        put_block(blocks, (1, y, z, 0), stone if y < floor else air)
                        put_block(blocks, (1, y, z, 1), air)
                goal = FootGoal((1, floor, 1))
                rules = replace(RULES, search_radius=1, vertical_radius=depth, max_ledge_drop=depth)
                # One proof pays for the descent and the following turn.
                plan = client.plan_navigation(goal, rules=rules)
                self.assertEqual(plan.nodes, ((0, 66, 0), (1, floor, 0), (1, floor, 1)))
                rules = replace(rules, max_expansions=plan.expanded)
                settled = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                def observe(event):
                    if event.kind == "transition_completed":
                        settled.append(client.feet_position)
                        if obstruct:
                            put_block(blocks, (1, floor + 1, 1, 0), stone)

                with patch.object(actor, "_send_typed_input", send):
                    result = await client.navigate(goal, rules=rules, ticks=100, timeout=6, on_event=observe)
                self.assertEqual(len(settled), 1)
                self.assertEqual(result.expanded, plan.expanded)
                self.assertFalse(result.release_failure)
                if obstruct:
                    self.assertFalse(result.arrived)
                    self.assertLess(client.feet_position[2], 1.)
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(result.stand_position, (1, floor, 1))
