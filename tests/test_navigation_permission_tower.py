import asyncio
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

from endpilot import FootGoal, ItemRegistrySnapshot, NavigationEdit, NavigationRules, PlayerAbilities
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
from endpilot.movement import Movement

from test_placement import STONE, _PlacementHarness


START = (0, 100, 0)
FLOOR = (0, 99, 0)
GOAL = FootGoal((0, 101, 0))
ITEM = 101
RULES = NavigationRules(search_radius=2, vertical_radius=2, allow_swimming=False, allow_sprinting=False,
                        allow_parkour=False, max_digs=0, support_block="minecraft:stone")


class NavigationTowerTests(_PlacementHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        movement._gap_jump_allowed = lambda: True
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.movement = movement
        self.blocks._player_game_type = "SURVIVAL"
        self.bot._inventory = self.inventory
        self.bot._creative._game_mode_generation = object()
        self.bot._creative.close = lambda: None
        self.bot._session = SimpleNamespace(
            item_registry=ItemRegistrySnapshot({ITEM: "minecraft:stone"}), close=AsyncMock(),
        )
        self.addAsyncCleanup(self.bot.close)

    async def chamber(self, *, count=2, low_roof=False, missing_secondary=False):
        blocks = []
        for x, y, z in product(range(-2, 3), range(98, 105), range(-2, 3)):
            cell = x, y, z
            air = x == z == 0 and 100 <= y <= 103 and not (low_roof and y == 103)
            blocks.append(self.block(cell, HASHED_AIR_RUNTIME_ID if air else STONE))
            secondary = 0xFFFFFFFE if missing_secondary and cell == (0, 103, 0) else HASHED_AIR_RUNTIME_ID
            blocks.append(self.block(cell, secondary, layer=1))
        pose = self.b.MovePlayerPacket(
            player_id=7, pos=self.b.Vec3(x=.5, y=101.62, z=.5), on_ground=True, reset_position=0,
        )
        await self.deliver(*blocks, pose, self.slot(0),
                           self.slot(count, slot=1, item_id=ITEM, block_runtime_id=STONE))
        self.wire.sent.clear()

    def inputs(self):
        return [p for p in self.wire.sent if isinstance(p, self.b.PlayerAuthInputPacket)]

    def jumps(self):
        flag = self.b.PlayerAuthInputPacket.InputData.START_JUMPING
        return [p for p in self.inputs() if flag in p.input_data]

    def clicks(self):
        return [p.variant_transaction for p in self.wire.sent if isinstance(p, self.b.InventoryTransactionPacket)]

    async def test_tower_preselects_one_material_and_settles_on_the_new_support(self):
        await self.chamber()
        plan = self.bot.plan_navigation(GOAL, rules=RULES)
        self.assertEqual((plan.status, plan.nodes, plan.edits), (
            "found", (START, GOAL.position), (NavigationEdit("place", START, START, "minecraft:stone"),),
        ))
        send = self.packets.send

        async def reply(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                await self.deliver(self.block(START, STONE),
                                   self.slot(1, slot=1, item_id=ITEM, block_runtime_id=STONE, net_id=22))

        self.packets.send = reply
        result = await self.bot.navigate(GOAL, rules=RULES, ticks=40, timeout=4)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertIsInstance(self.wire.sent[0], self.b.MobEquipmentPacket)
        self.assertEqual(len(self.jumps()), 1)
        click, = self.clicks()
        self.assertEqual((click.pos.x, click.pos.y, click.pos.z, click.face, click.slot), (*FLOOR, 1, 1))
        self.assertGreater(click.from_pos.y - 1.62, GOAL.position[1] + .01)
        self.assertTrue(all((p.pos.x, p.pos.z, p.move.x, p.move.y) == (.5, .5, 0., 0.) for p in self.inputs()))
        self.assertEqual(self.inventory._observed_stack(1).count, 1)
        for frame in self.inputs()[-2:]:
            self.assertAlmostEqual(frame.pos.y - 1.62, 101., places=4)
            self.assertEqual((frame.pos_delta.x, frame.pos_delta.y, frame.pos_delta.z), (0., 0., 0.))

    async def test_tower_rejects_quota_inventory_headroom_and_build_permission_before_takeoff(self):
        self.addCleanup(setattr, self.bot, "_player_state", None)
        cases = ((replace(RULES, max_placements=0), {}, False), (RULES, {"count": 0}, False),
                 (RULES, {"low_roof": True}, False), (RULES, {"missing_secondary": True}, False), (RULES, {}, True))
        for rules, chamber, denied in cases:
            with self.subTest(chamber=chamber, denied=denied, limit=rules.max_placements):
                await self.chamber(**chamber)
                self.bot._player_state = SimpleNamespace(abilities=PlayerAbilities(
                    abilities_set=1 << int(self.b.AbilitiesIndex.BUILD),
                )) if denied else None
                plan = self.bot.plan_navigation(GOAL, rules=rules)
                self.assertNotEqual(plan.status, "found")
                result = await self.bot.navigate(GOAL, rules=rules, ticks=40, timeout=4)
                self.bot._player_state = None
                self.assertNotEqual(result.status, "reached")
                if denied:
                    self.assertEqual((result.status, result.reason), ("rejected", "build_permission"))
                self.assertEqual((self.jumps(), self.clicks()), ([], []))

    async def test_tower_cancellation_after_accepted_jump_has_no_placement_and_releases_jump(self):
        await self.chamber()
        send = self.packets.send
        launched = asyncio.Event()

        async def pause_after_launch(packet, **kwargs):
            await send(packet, **kwargs)
            flag = self.b.PlayerAuthInputPacket.InputData.START_JUMPING
            if isinstance(packet, self.b.PlayerAuthInputPacket) and flag in packet.input_data:
                launched.set()
                await asyncio.Future()

        self.packets.send = pause_after_launch
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES, ticks=40, timeout=4))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(launched.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertEqual(len(self.jumps()), 1)
        self.assertEqual(self.clicks(), [])
        released = self.b.PlayerAuthInputPacket.InputData.JUMP_RELEASED_RAW
        self.assertTrue(any(released in p.input_data for p in self.inputs()[1:]))
        self.assertFalse(self.movement._jump_was_pressed)
        launch, = self.jumps()
        self.assertGreater(launch.pos.y - 1.62, START[1])

        async def original_foot():
            return await self.bot.navigate(FootGoal(START), rules=RULES, ticks=0, timeout=2)

        self.assertNotEqual((await original_foot()).status, "reached")
        self.assertEqual(self.movement._pending_landing[0], launch.client_tick)
        await self.deliver(self.b.CorrectPlayerMovePredictionPacket(
            tick=launch.client_tick - 1, pos=self.b.Vec3(x=.5, y=101.62, z=.5), on_ground=True,
        ))
        self.assertNotEqual((await original_foot()).status, "reached")
        await self.deliver(self.b.CorrectPlayerMovePredictionPacket(
            tick=launch.client_tick + 1, pos=self.b.Vec3(x=.5, y=101.62, z=.5), on_ground=True,
        ))
        self.assertIsNone(self.movement._pending_landing)
        self.assertEqual((await original_foot()).status, "reached")
        self.assertEqual((len(self.jumps()), self.clicks()), (1, []))

    async def test_tower_cancellation_before_transport_leaves_the_original_foot_confirmed(self):
        await self.chamber()
        send = self.packets.send
        blocked = asyncio.Event()

        async def pause_before_launch(packet, **kwargs):
            flag = self.b.PlayerAuthInputPacket.InputData.START_JUMPING
            if isinstance(packet, self.b.PlayerAuthInputPacket) and flag in packet.input_data:
                blocked.set()
                await asyncio.Future()
            await send(packet, **kwargs)

        self.packets.send = pause_before_launch
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES, ticks=40, timeout=4))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(blocked.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertEqual((self.inputs(), self.clicks()), ([], []))
        self.assertIsNone(self.movement._pending_landing)
        result = await self.bot.navigate(FootGoal(START), rules=RULES, ticks=0, timeout=2)
        self.assertEqual((result.status, result.stand_position), ("reached", START))

    async def test_tower_rechecks_headroom_after_building_the_jump_packet(self):
        await self.chamber()
        send = self.packets.send
        attempted = False

        async def block_before_write(packet, **kwargs):
            nonlocal attempted
            flag = self.b.PlayerAuthInputPacket.InputData.START_JUMPING
            if isinstance(packet, self.b.PlayerAuthInputPacket) and flag in packet.input_data:
                attempted = True
                await self.deliver(self.block((0, 103, 0), STONE))
            await send(packet, **kwargs)

        self.packets.send = block_before_write
        result = await self.bot.navigate(GOAL, rules=RULES, ticks=40, timeout=4)
        self.assertTrue(attempted)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual((self.jumps(), self.clicks()), ([], []))
        self.assertFalse(self.movement._jump_was_pressed)

    async def test_tower_requires_the_debit_even_if_the_new_block_supports_the_landing(self):
        await self.chamber()
        send = self.packets.send

        async def world_only(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                await self.deliver(self.block(START, STONE))

        self.packets.send = world_only
        result = await self.bot.navigate(GOAL, rules=RULES, ticks=16, timeout=3)
        self.assertEqual(result.status, "unknown")
        self.assertEqual((len(self.jumps()), len(self.clicks())), (1, 1))
        self.assertEqual(self.inventory._observed_stack(1).count, 2)

    async def test_tower_cancellation_during_click_write_does_not_repeat_the_click(self):
        await self.chamber()
        send = self.packets.send
        clicked = asyncio.Event()

        async def pause_after_click(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                clicked.set()
                await asyncio.Future()

        self.packets.send = pause_after_click
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES, ticks=40, timeout=4))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(clicked.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertEqual((len(self.jumps()), len(self.clicks())), (1, 1))
        self.assertTrue(all(not (p.move.x or p.move.y) for p in self.inputs()))
        self.assertFalse(self.movement._jump_was_pressed)

    async def test_tower_unlimited_placement_still_uses_actual_inventory(self):
        await self.chamber()
        await self.deliver(self.block((0, 104, 0)))
        goal = FootGoal((0, 102, 0))
        limited = replace(RULES, max_placements=1)
        self.assertNotEqual(self.bot.plan_navigation(goal, rules=limited).status, "found")
        plan = self.bot.plan_navigation(goal, rules=RULES)
        self.assertEqual((plan.status, plan.nodes), ("found", (START, GOAL.position, goal.position)))
        self.assertEqual(tuple(edit.position for edit in plan.edits), (START, GOAL.position))
        send = self.packets.send

        async def reply_each_placement(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                click = packet.variant_transaction
                remaining = 2 - len(self.clicks())
                await self.deliver(self.block((click.pos.x, click.pos.y + 1, click.pos.z), STONE),
                                   self.slot(remaining, slot=1, item_id=ITEM, block_runtime_id=STONE, net_id=22))

        self.packets.send = reply_each_placement
        result = await self.bot.navigate(goal, rules=RULES, ticks=50, timeout=4)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual((len(self.jumps()), len(self.clicks()), self.inventory._observed_stack(1).count), (2, 2, 0))
