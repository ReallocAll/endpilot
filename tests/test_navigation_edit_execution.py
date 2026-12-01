import asyncio
from dataclasses import replace
from itertools import product
from struct import pack, unpack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from endpilot import (
    AllGoal, BlockFaceGoal, BlockFaceMatch, EntityNearGoal, FootGoal, ItemRegistrySnapshot, NavigationEdit,
    NavigationRules, PlayerAbilities, XZGoal,
)
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, vanilla_block_state_from_properties
from endpilot.entities import Entities
from endpilot.movement import Movement
from test_placement import STONE, _PlacementHarness
from test_scheduled_input import ManualClock


START = (0, 100, 0)
DESTINATION = (4, 100, 0)
OBSTACLE = (2, 100, 0)
DISTANT = (10, 100, 0)
FAR_WALL = (8, 100, 0)
GAP = (1, 99, 0)
DESCENT_START = (0, 101, 0)
DESCENT_GOAL = FootGoal((2, 100, 0))
DESCENT_OBSTACLE = (1, 101, 0)
PICKAXE_ID = 100
STONE_ID = 101
OTHER_ITEM_ID = 102
STONE_NAME = "minecraft:stone"
WATER = vanilla_block_state_from_properties("minecraft:water", {"liquid_depth": 0}, hashed=True).runtime_id
EDIT_RULES = NavigationRules(
    search_radius=5, vertical_radius=1, max_digs=0, max_placements=0,
    allow_swimming=False, allow_sprinting=False, allow_parkour=False,
    dig_blocks=(STONE_NAME,), support_block=STONE_NAME,
)
DIG = replace(EDIT_RULES, max_digs=1)
PLACE = replace(EDIT_RULES, max_placements=1)


class NavigationEditExecutionTests(_PlacementHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.bot._inventory = self.inventory
        self.bot._creative._game_mode_generation = object()
        self.bot._creative.close = lambda: None
        self.bot._session = SimpleNamespace(
            item_registry=ItemRegistrySnapshot({PICKAXE_ID: "minecraft:stone_pickaxe", STONE_ID: STONE_NAME}),
            close=AsyncMock(),
        )
        self.movement = movement
        self.addAsyncCleanup(self.bot.close)

    async def corridor(self, *, obstacle=None, gap=None, gaps=(), tool=True, support=0, unknown_secondary=None,
                       unknown=None, end=DESTINATION[0]):
        terrain = []
        for x, y, z in product(range(-1, end + 2), range(98, 104), range(-1, 2)):
            cell = (x, y, z)
            if cell == unknown:
                continue
            tunnel = z == 0 and 0 <= x <= end and y in (100, 101)
            runtime_id = STONE if cell == obstacle or (not tunnel and cell not in (gap, *gaps)) else HASHED_AIR_RUNTIME_ID
            terrain.append(self.block(cell, runtime_id))
            if cell != unknown_secondary:
                terrain.append(self.block(cell, layer=1))
        x, y, z = START
        pose = self.b.MovePlayerPacket(
            player_id=7, pos=self.b.Vec3(x=x + 0.5, y=y + 1.62, z=z + 0.5),
            on_ground=True, reset_position=0,
        )
        await self.deliver(*terrain, pose,
                           self.slot(int(tool), item_id=PICKAXE_ID, block_runtime_id=0),
                           self.slot(support, slot=1, item_id=STONE_ID, block_runtime_id=STONE))
        self.wire.sent.clear()

    async def descent(self, *, on_ground=True):
        obsidian = vanilla_block_state_from_properties("minecraft:obsidian", {}, hashed=True).runtime_id
        terrain = []
        for cell in product(range(-1, 4), range(98, 104), range(-1, 2)):
            x, y, z = cell
            clear = z == 0 and (x == 0 and y in (101, 102) or x in (1, 2) and y in (100, 101, 102))
            runtime_id = STONE if cell == DESCENT_OBSTACLE else HASHED_AIR_RUNTIME_ID if clear else obsidian
            terrain.extend((self.block(cell, runtime_id), self.block(cell, layer=1)))
        pose = self.b.MovePlayerPacket(
            player_id=7, pos=self.b.Vec3(x=0.5, y=102.62, z=0.5), on_ground=on_ground, reset_position=0,
        )
        self.movement._gap_jump_allowed = lambda: True
        await self.deliver(
            *terrain, self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType.SURVIVAL), pose,
            self.slot(1, item_id=PICKAXE_ID, block_runtime_id=0),
        )
        self.wire.sent.clear()

    @property
    def goal(self):
        return AllGoal((XZGoal((DESTINATION[0], DESTINATION[2])), FootGoal(DESTINATION)))

    def mining_actions(self):
        return [action for packet in self.wire.sent if isinstance(packet, self.b.PlayerAuthInputPacket)
                for action in (packet.player_block_actions or ())]

    def placement_clicks(self):
        return [packet for packet in self.wire.sent if isinstance(packet, self.b.InventoryTransactionPacket)]

    def equipment_packets(self):
        return [packet for packet in self.wire.sent if isinstance(packet, self.b.MobEquipmentPacket)]

    def observe_entities(self):
        self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        self.bot._entities.start()

    def placement_actor_metadata(self, height):
        b = self.b
        return b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=index, payload=payload(value=value))
            for index, payload, value in (
                (0, b.DataItemInt64Payload, 0), (92, b.DataItemInt64Payload, 0),
                (38, b.DataItemFloatPayload, 1.0), (53, b.DataItemFloatPayload, 0.6),
                (54, b.DataItemFloatPayload, height),
            )
        ])

    async def placement_villager(self, x):
        b = self.b
        self.observe_entities()
        await self.deliver(b.AddActorPacket(
            entity_id=41, runtime_id=42, actor_type="minecraft:villager_v2",
            pos=b.Vec3(x=x, y=99, z=0.5), velocity=b.Vec3(y=-0.00001), data=self.placement_actor_metadata(1.9),
        ), b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=42, is_on_ground=True, rot_y_head=1)))

    def move_placement_villager(self, x):
        b = self.b
        return b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=42, new_position_x=x, new_position_y=99, new_position_z=0.5, is_on_ground=True,
        ))

    def reply_to_inventory_transfers(self, *, verdict="SUCCESS", partial=False, moved_count=None):
        b = self.b
        original_send = self.packets.send
        transfers = []

        async def send(packet, **kwargs):
            await original_send(packet, **kwargs)
            if isinstance(packet, b.InteractPacket):
                self.assertEqual(packet.action, b.InteractPacket.Action.OPEN_INVENTORY)
                self.wire.push(b.ContainerOpenPacket(container_id=2, type=b.ContainerType.INVENTORY,
                                                     entity_unique_id=-1))
            elif isinstance(packet, b.ContainerClosePacket):
                self.wire.push(b.ContainerClosePacket(
                    container_id=packet.container_id, container_type=packet.container_type,
                    server_initiated_close=True,
                ))
            elif isinstance(packet, b.ItemStackRequestPacket):
                request, = packet.requests
                action, = request.actions
                source, destination = int(action.source.slot), int(action.destination.slot)
                transfers.append((source, destination))
                carried = self.inventory._observed_stack(source)
                target = self.inventory._observed_stack(destination)
                if target.item_id:
                    self.assertIsInstance(action, b.ItemStackRequestCereal.SwapActionData)
                    after = ((source, target.count, target.net_id), (destination, carried.count, carried.net_id))
                else:
                    self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
                    self.assertEqual(action.amount, carried.count)
                    moved = carried.count if moved_count is None else moved_count
                    left = carried.count - moved
                    after = ((source, left, carried.net_id if left else None),
                             (destination, moved, carried.net_id + 1000))
                if verdict is None:
                    return
                corrections = []
                for index, count, net_id in reversed(after):
                    corrections.append(b.ItemStackResponseSlotInfo(
                        slot=index, requested_slot=index, amount=count,
                        item_stack_net_id=None if not net_id else b.ItemStackNetId(raw_id=net_id),
                    ))
                self.wire.push(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
                    client_request_id=request.client_request_id, result=b.ItemStackNetResult[verdict],
                    containers=[b.ItemStackResponseContainerInfo(full_container_name=action.source.full_container_name,
                                                                slots=corrections[:1] if partial else corrections)]
                    if verdict == "SUCCESS" else None,
                )]))

        self.packets.send = send
        return transfers

    async def arm_mining(self, *, goal=None, rules=DIG, **kwargs):
        sent = asyncio.Event()

        def observe(packet_id):
            if self.mining_actions():
                sent.set()

        stop = self.packets.subscribe_sent(observe)
        pending = asyncio.create_task(self.bot.navigate(self.goal if goal is None else goal, rules=rules, **kwargs))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(sent.wait(), 3)
        finally:
            stop()
        return pending

    async def test_dig_waits_for_air_then_replans_original_goal(self):
        await self.corridor(obstacle=OBSTACLE)
        plan = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual(plan.status, "found")
        edit, = plan.edits
        self.assertEqual(edit, NavigationEdit("dig", edit.stance, OBSTACLE, STONE_NAME))
        self.assertEqual(self.wire.sent, [])
        plans = []
        pending = await self.arm_mining(on_plan=plans.append)
        actions = self.mining_actions()
        self.assertEqual([a.player_action_type.name for a in actions], ["START_DESTROY_BLOCK"])
        self.assertEqual((actions[0].pos.x, actions[0].pos.y, actions[0].pos.z), OBSTACLE)
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), edit.stance)
        await self.deliver(self.block(OBSTACLE, STONE), self.block(OBSTACLE, layer=1))
        self.assertFalse(pending.done())
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual([plan.goal for plan in plans], [self.goal, self.goal])
        self.assertEqual(plans[1].edits, ())
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assertIsNone(self.blocks.mining_target)

    async def test_descent_dig_waits_for_air_then_landing_and_continues_to_goal(self):
        self.enterContext(ManualClock().patch_movement())
        await self.descent()
        plans = []
        mining = asyncio.Event()
        upper_y = self.movement.position[1]
        airborne_y = None
        landing_moves = []
        grounded_tick = None
        resumed = None

        def report_position(frame, *, x, y, on_ground):
            self.wire.push(self.b.CorrectPlayerMovePredictionPacket(
                pos=self.b.Vec3(x=x, y=y, z=0.5), pos_delta=self.b.Vec3(x=0, y=0, z=0),
                on_ground=on_ground, tick=frame.client_tick,
            ))

        def observe(packet_id):
            nonlocal airborne_y, grounded_tick, resumed
            if packet_id != self.b.PlayerAuthInputPacket.ID:
                return
            frame = self.wire.sent[-1]
            if frame.player_block_actions:
                mining.set()
            elif airborne_y is None:
                # The first direction frame can report a tiny negative delta from wire rounding.
                if frame.pos.y < upper_y - 0.01:
                    airborne_y = frame.pos.y
                    report_position(frame, x=1.6, y=102.38, on_ground=False)
            elif grounded_tick is None:
                direction = (frame.move.x, frame.move.y)
                landing_moves.append(direction)
                if direction == (0.0, 0.0) and len(landing_moves) in (1, 3):
                    if len(landing_moves) == 3:
                        grounded_tick = frame.client_tick
                    report_position(frame, x=1.5, y=101.62, on_ground=grounded_tick is not None)
            elif resumed is None and (frame.move.x or frame.move.y):
                resumed = frame.client_tick, self.movement._observed_ground, self.movement._last_correction_tick

        unsubscribe = self.packets.subscribe_sent(observe)
        self.addCleanup(unsubscribe)
        pending = asyncio.create_task(self.bot.navigate(DESCENT_GOAL, rules=DIG, on_plan=plans.append))
        self.addAsyncCleanup(self.stop_task, pending)
        await asyncio.wait_for(mining.wait(), 3)
        action, = self.mining_actions()
        self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z, action.facing), (*DESCENT_OBSTACLE, 4))
        self.assertEqual(plans[0].edits, (NavigationEdit("dig", DESCENT_START, DESCENT_OBSTACLE, STONE_NAME),))
        await self.deliver(self.block(DESCENT_OBSTACLE, STONE))
        self.assertFalse(pending.done())
        self.assertIsNone(airborne_y)

        await self.deliver(self.block(DESCENT_OBSTACLE))
        result = await asyncio.wait_for(pending, 4)
        self.assertIsNotNone(airborne_y)
        self.assertLess(airborne_y, upper_y - 0.01)
        self.assertGreaterEqual(len(landing_moves), 3)
        self.assertEqual(landing_moves, [(0.0, 0.0)] * len(landing_moves))
        self.assertIsNotNone(grounded_tick)
        self.assertIsNotNone(resumed)
        resumed_tick, on_ground, correction_tick = resumed
        self.assertGreater(resumed_tick, grounded_tick)
        self.assertEqual((on_ground, correction_tick), (True, grounded_tick))
        self.assertEqual((result.status, result.stand_position), ("reached", DESCENT_GOAL.position))
        self.assertTrue(all(plan.goal == DESCENT_GOAL for plan in plans))
        self.assertEqual((plans[1].start, plans[1].edits), (DESCENT_START, ()))
        self.assertEqual(sum(action.player_action_type.name == "START_DESTROY_BLOCK" for action in self.mining_actions()), 1)

    async def test_descent_does_not_dig_without_permission_or_grounded_stance(self):
        for rules, on_ground in ((replace(DIG, max_digs=0), True), (DIG, False)):
            with self.subTest(rules=rules, on_ground=on_ground):
                await self.descent(on_ground=on_ground)
                result = await self.bot.navigate(DESCENT_GOAL, rules=rules, timeout=0.5)
                self.assertIn(result.status, ("unknown", "unreachable"))
                self.assertEqual(self.wire.sent, [])
                self.assertEqual(self.blocks.observed_block(DESCENT_OBSTACLE).runtime_id, STONE)

    async def test_water_at_commit_invalidates_a_dry_dig(self):
        await self.corridor(obstacle=(1, 100, 0))
        original_send = self.movement._send_block_actions_owned
        became_wet = False

        async def wet_before_start(actions, **kwargs):
            nonlocal became_wet
            if any(action == "START_DESTROY_BLOCK" for action, _, _ in actions):
                await self.deliver(self.block((1, 100, -1), WATER))
                became_wet = True
            return await original_send(actions, **kwargs)

        self.assertEqual(self.bot.plan_navigation(self.goal, rules=DIG).status, "found")
        with patch.object(self.movement, "_send_block_actions_owned", wet_before_start):
            result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertTrue(became_wet)
        self.assertEqual(result.status, "unreachable")
        self.assertEqual(self.mining_actions(), [])
        self.assertIsNone(self.blocks.mining_target)

    async def test_stale_mining_submission_reproves_with_the_client_clock_running(self):
        for x, z in product(range(-3, 3), range(-2, 2)):
            self.blocks._set_sub_chunk((x, 6, z), None)
        target = (40, 100, 0)
        obstacle = (1, 100, 0)
        await self.corridor(obstacle=obstacle, end=target[0])
        encode = self.bot.protocol.encode
        obsidian = vanilla_block_state_from_properties("minecraft:obsidian", {}, hashed=True).runtime_id
        floor = [self.block((x, 99, z), obsidian) for x, z in product(range(-40, -1), range(-25, 26))]
        floor.extend((self.block((-1, 100, 0)), self.block((-1, 101, 0))))
        for block in floor:
            self.blocks._on_packet(encode(block))
        rules = replace(DIG, vertical_radius=0, search_radius=45)
        goal = FootGoal(target)
        clock = self.movement._clock
        clock.start()
        attempt_tick = None
        preview = []
        actual_start = asyncio.Event()
        original_send = self.movement._send_block_actions_owned

        async def mutate_before_start(actions, **kwargs):
            nonlocal attempt_tick
            if attempt_tick is None and any(action == "START_DESTROY_BLOCK" for action, _, _ in actions):
                attempt_tick = clock.tick
                self.blocks._on_packet(encode(self.block((0, 99, 0), obsidian)))
            return await original_send(actions, **kwargs)

        def observe(_):
            if any(action.player_action_type.name == "START_DESTROY_BLOCK" for action in self.mining_actions()):
                actual_start.set()

        unsubscribe = self.packets.subscribe_sent(observe)
        with patch.object(self.movement, "_send_block_actions_owned", mutate_before_start):
            navigation = asyncio.create_task(self.bot.navigate(goal, rules=rules, timeout=12, on_plan=preview.append))
            try:
                await asyncio.wait_for(actual_start.wait(), 10)
                self.assertGreaterEqual(clock.tick - attempt_tick, 2)
                self.assertGreater(preview[0].expanded, 1_000)
                actual, = self.mining_actions()
                self.assertEqual((actual.pos.x, actual.pos.y, actual.pos.z), obstacle)
            finally:
                unsubscribe()
                navigation.cancel()
                await asyncio.gather(navigation, return_exceptions=True)

    async def test_water_during_mining_releases_it(self):
        await self.corridor(obstacle=(1, 100, 0))
        pending = await self.arm_mining()
        await self.deliver(self.block((1, 100, -1), WATER, layer=1))
        self.assertEqual((await asyncio.wait_for(pending, 1)).status, "unknown")
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertIsNone(self.blocks.mining_target)

    async def test_new_water_replans_to_the_other_dig(self):
        primary, alternate = (1, 100, 0), (1, 100, 1)
        side_water = self.block((1, 100, -1), WATER)
        original_send = self.movement._send_block_actions_owned
        for change_at in ("plan", "start"):
            with self.subTest(change_at=change_at):
                await self.corridor(obstacle=primary)
                extra = [self.block((x, y, 1)) for x, y in product(range(3), (100, 101))
                         if (x, y, 1) != alternate]
                for x, y in product(range(-1, DESTINATION[0] + 2), range(98, 104)):
                    extra.append(self.block((x, y, 2), STONE))
                    extra.append(self.block((x, y, 2), layer=1))
                await self.deliver(*extra)
                plans = []

                def observe_plan(plan):
                    plans.append(plan)
                    if change_at == "plan" and len(plans) == 1:
                        self.blocks._on_packet(self.bot.protocol.encode(side_water))

                async def wet_before_start(actions, **kwargs):
                    if change_at == "start" and any(
                        kind == "START_DESTROY_BLOCK" and position == primary for kind, position, _ in actions
                    ):
                        await self.deliver(side_water)
                    return await original_send(actions, **kwargs)

                with patch.object(self.movement, "_send_block_actions_owned", wet_before_start):
                    pending = await self.arm_mining(on_plan=observe_plan)
                    starts = [a for a in self.mining_actions() if a.player_action_type.name == "START_DESTROY_BLOCK"]
                    start, = starts
                    self.assertEqual((start.pos.x, start.pos.y, start.pos.z), alternate)
                    await self.deliver(self.block(alternate))
                    result = await asyncio.wait_for(pending, 5)
                self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
                self.assertEqual([edit.position for plan in plans for edit in plan.edits], [primary, alternate])
                self.assertEqual(self.blocks.observed_block(primary).runtime_id, STONE)

    async def test_dig_does_not_advance_after_the_air_receipt_matches(self):
        await self.corridor(obstacle=OBSTACLE, tool=False)
        await self.deliver(self.slot(1, slot=19, item_id=PICKAXE_ID, net_id=75, block_runtime_id=0))
        moves = self.reply_to_inventory_transfers()
        wait_for_packet = self.packets.wait_for_packet
        delayed_updates = []
        plans = []

        async def delay_mining_receipt(packet_ids, **kwargs):
            raw = await wait_for_packet(packet_ids, **kwargs)
            if raw.packet_id == self.b.UpdateBlockPacket.ID:
                delayed_updates.append(raw)
                await asyncio.sleep(0.10)
            return raw

        with patch.object(self.packets, "wait_for_packet", delay_mining_receipt):
            pending = await self.arm_mining(on_plan=plans.append)
            self.assertEqual(moves, [(19, 0)])
            await self.deliver(self.block(OBSTACLE), self.block(OBSTACLE, layer=1))
            result = await asyncio.wait_for(pending, 3)

        self.assertEqual(len(delayed_updates), 1)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertEqual([plan.goal for plan in plans], [self.goal, self.goal])
        self.assertEqual(plans[1].edits, ())

    async def test_partial_route_replans_for_a_distant_dig_then_reaches_original_goal(self):
        obstacle = (7, 100, 0)
        goal = FootGoal((9, 100, 0))
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=obstacle, end=goal.position[0])
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((initial.status, initial.endpoint, initial.edits), ("partial", (5, 100, 0), ()))

        plans = []
        mining = asyncio.Event()

        def observe(_):
            if self.mining_actions():
                mining.set()

        unsubscribe = self.packets.subscribe_sent(observe)
        pending = asyncio.create_task(self.bot.navigate(goal, rules=rules, on_plan=plans.append))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(mining.wait(), 8)
        finally:
            unsubscribe()

        self.assertFalse(pending.done())
        self.assertEqual(plans[0], initial)
        conditional = plans[1]
        self.assertEqual((conditional.status, conditional.start, conditional.endpoint),
                         ("found", initial.endpoint, goal.position))
        edit, = conditional.edits
        self.assertEqual((edit.kind, edit.position), ("dig", obstacle))
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), edit.stance)
        action, = self.mining_actions()
        self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z), obstacle)

        await self.deliver(self.block(obstacle))
        result = await asyncio.wait_for(pending, 4)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([plan.goal for plan in plans], [goal, goal, goal])
        self.assertEqual((plans[2].start, plans[2].edits), (edit.stance, ()))
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_edit_does_not_authorize_a_partial_route(self):
        goal = FootGoal((9, 100, 0))
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=OBSTACLE, end=goal.position[0])
        await self.deliver(self.block(FAR_WALL, STONE))

        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.edits), ("unreachable", (), ()))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 0, None))
        self.assertEqual(self.wire.sent, [])

    async def test_observed_cross_window_dig_reaches_the_original_goal(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=OBSTACLE, end=DISTANT[0])

        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.edits), ("unreachable", (), ()))
        self.assertEqual(self.wire.sent, [])

        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, on_plan=plans.append)
        proof, = plans
        self.assertEqual((proof.status, proof.goal, proof.endpoint, proof.matches), ("found", goal, DISTANT, ()))
        self.assertEqual(proof.nodes, tuple((x, 100, 0) for x in range(DISTANT[0] + 1)))
        self.assertEqual(proof.edits, (NavigationEdit("dig", (1, 100, 0), OBSTACLE, STONE_NAME),))
        action, = self.mining_actions()
        self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z), OBSTACLE)
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), proof.edits[0].stance)
        await self.deliver(self.block(OBSTACLE, STONE))
        self.assertFalse(pending.done())
        self.assertEqual(plans, [proof])

        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 8)
        self.assertEqual((result.status, result.stand_position), ("reached", DISTANT))
        self.assertEqual([(plan.status, plan.goal, plan.edits) for plan in plans[1:]],
                         [("partial", goal, ()), ("found", goal, ())])

    async def test_cross_window_proof_needs_observed_traversal_and_resources(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0)
        bedrock = vanilla_block_state_from_properties(
            "minecraft:bedrock", {"infiniburn_bit": 0}, hashed=True,
        ).runtime_id
        for case, terrain, budget, status in (
            ("unknown", {"unknown": FAR_WALL}, rules.max_expansions, "unknown"),
            ("bedrock", {}, rules.max_expansions, "unreachable"),
            ("budget", {}, 4, "budget"),
            ("no tool", {"tool": False}, rules.max_expansions, "unreachable"),
        ):
            with self.subTest(case=case):
                await self.corridor(obstacle=OBSTACLE, end=DISTANT[0], **terrain)
                if case == "bedrock":
                    await self.deliver(self.block(FAR_WALL, bedrock))
                result = await self.bot.navigate(goal, rules=replace(rules, max_expansions=budget))
                self.assertEqual((result.status, result.frames, result.stand_position), (status, 0, None))
                if status == "budget":
                    self.assertEqual(result.expanded, budget)
                self.assertEqual(self.wire.sent, [])

    async def passage_with_obstacle(self, passage):
        await self.corridor(obstacle=OBSTACLE, end=DISTANT[0])
        xs, zs = zip(*passage, strict=True)
        terrain = []
        for x, y, z in product(range(min(xs) - 1, max(xs) + 2), range(99, 103), range(min(zs) - 1, max(zs) + 2)):
            cell = x, y, z
            open_cell = (x, z) in passage and y in (100, 101) and cell != OBSTACLE
            terrain.extend((self.block(cell, HASHED_AIR_RUNTIME_ID if open_cell else STONE), self.block(cell, layer=1)))
        await self.deliver(*terrain)

    async def branched_corridor(self):
        # The closer exit at z=3 ends at x=6. Its recentered window cannot
        # reach the through passage at z=-4.
        passage = {(x, 3) for x in range(2, 7)} | {(x, -4) for x in range(2, 11)}
        passage |= {(2, z) for z in range(-4, 4)} | {(10, z) for z in range(-4, 1)}
        passage |= {(0, 0), (1, 0)}
        await self.passage_with_obstacle(passage)

    async def test_cross_window_edit_continues_through_the_proved_exit(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0)
        await self.branched_corridor()
        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, ticks=250, on_plan=plans.append)
        proof, = plans
        self.assertEqual((proof.status, proof.endpoint), ("found", DISTANT))
        self.assertIn((5, 100, -4), proof.nodes)
        self.assertNotIn((6, 100, 3), proof.nodes)
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 12)
        self.assertEqual((result.status, result.stand_position), ("reached", DISTANT))
        self.assertEqual([(plan.status, plan.goal, plan.endpoint, plan.edits) for plan in plans[1:]],
                         [("partial", goal, (5, 100, -4), ()), ("found", goal, DISTANT, ())])

    async def test_cross_window_edit_replans_when_suffix_closes_at_receipt(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0, max_digs=2)
        await self.branched_corridor()
        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, on_plan=plans.append)
        bedrock = vanilla_block_state_from_properties(
            "minecraft:bedrock", {"infiniburn_bit": 0}, hashed=True,
        ).runtime_id
        await self.deliver(self.block((FAR_WALL[0], 100, -4), bedrock), self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 12)
        self.assertEqual((result.status, result.stand_position), ("range_limited", None))
        self.assertLessEqual(result.expanded, rules.max_expansions)
        self.assertEqual([(plan.status, plan.goal, plan.endpoint) for plan in plans],
                         [("found", goal, DISTANT), ("partial", goal, (5, 100, 3))])
        starts = [action for action in self.mining_actions() if action.player_action_type.name == "START_DESTROY_BLOCK"]
        self.assertEqual([(action.pos.x, action.pos.y, action.pos.z) for action in starts], [OBSTACLE])
        self.assertEqual(self.equipment_packets(), [])
        self.assertEqual(self.placement_clicks(), [])

    async def test_cross_window_edit_uses_the_observed_detour_after_receipt(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0, max_digs=2, costs=replace(DIG.costs, dig=1))
        detour = {(x, 1) for x in range(2, 5)}
        await self.passage_with_obstacle({(x, 0) for x in range(DISTANT[0] + 1)} | detour)
        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, ticks=250, on_plan=plans.append)
        await self.deliver(self.block((3, 100, 0), STONE), self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 12)
        self.assertEqual((result.status, result.stand_position), ("reached", DISTANT))
        self.assertEqual([(plan.status, plan.goal) for plan in plans],
                         [("found", goal), ("partial", goal), ("found", goal)])
        self.assertTrue({(x, 100, z) for x, z in detour}.issubset(plans[1].nodes))
        starts = [action for action in self.mining_actions() if action.player_action_type.name == "START_DESTROY_BLOCK"]
        self.assertEqual([(action.pos.x, action.pos.y, action.pos.z) for action in starts], [OBSTACLE])

    async def test_cross_window_edit_uses_a_different_exit_to_avoid_a_second_dig(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0, max_digs=2)
        passage = {(x, 0) for x in range(DISTANT[0] + 1)} | {(x, -4) for x in range(2, 11)}
        passage |= {(x, z) for x in (2, 10) for z in range(-3, 0)}
        await self.passage_with_obstacle(passage)
        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, ticks=250, on_plan=plans.append)
        proof, = plans
        self.assertEqual(proof.nodes, tuple((x, 100, 0) for x in range(DISTANT[0] + 1)))
        await self.deliver(self.block((3, 100, 0), STONE), self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 12)
        self.assertEqual((result.status, result.stand_position), ("reached", DISTANT))
        self.assertEqual([(plan.status, plan.goal, plan.endpoint, plan.edits) for plan in plans[1:]],
                         [("partial", goal, (5, 100, -4), ()), ("found", goal, DISTANT, ())])
        starts = [action for action in self.mining_actions() if action.player_action_type.name == "START_DESTROY_BLOCK"]
        self.assertEqual([(action.pos.x, action.pos.y, action.pos.z) for action in starts], [OBSTACLE])

    async def test_cross_window_edit_can_take_an_exit_that_first_moves_away_from_goal(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0)
        passage = {(x, 0) for x in range(5)} | {(4, z) for z in range(1, 7)}
        passage |= {(x, 6) for x in range(5, 11)} | {(10, z) for z in range(6)}
        await self.passage_with_obstacle(passage)
        plans = []
        pending = await self.arm_mining(goal=goal, rules=rules, ticks=360, timeout=25, on_plan=plans.append)
        proof, = plans
        exits = [(4, 100, 5), (9, 100, 6), (10, 100, 1)]
        self.assertEqual((proof.status, proof.goal, proof.endpoint), ("found", goal, DISTANT))
        self.assertEqual(proof.nodes[proof.nodes.index(exits[0]) + 1], (4, 100, 6))
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 20)
        self.assertEqual((result.status, result.stand_position), ("reached", DISTANT))
        self.assertEqual([(plan.status, plan.goal, plan.endpoint, plan.edits) for plan in plans[1:]],
                         [("partial", goal, exit, ()) for exit in exits] + [("found", goal, DISTANT, ())])

    async def test_cross_window_suffix_blocked_by_callback_prevents_equipping_or_digging(self):
        goal = FootGoal(DISTANT)
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=OBSTACLE, end=DISTANT[0], tool=False)
        await self.deliver(self.slot(1, slot=19, item_id=PICKAXE_ID, net_id=75, block_runtime_id=0))
        plans = []

        def block_suffix(plan):
            plans.append(plan)
            self.blocks._on_packet(self.bot.protocol.encode(self.block(FAR_WALL, STONE)))

        result = await self.bot.navigate(goal, rules=rules, on_plan=block_suffix)
        self.assertEqual(result.status, "unreachable")
        proof, = plans
        self.assertEqual((proof.status, proof.endpoint), ("found", DISTANT))
        self.assertGreater(result.expanded, proof.expanded)
        self.assertEqual(self.mining_actions(), [])
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.equipment_packets(), [])
        self.assertFalse(any(isinstance(packet, (self.b.InteractPacket, self.b.ItemStackRequestPacket))
                             for packet in self.wire.sent))

    async def test_observed_cross_window_support_needs_both_receipts(self):
        wall = (DISTANT[0] + 1, DISTANT[1], DISTANT[2])
        goal = AllGoal((FootGoal(DISTANT), BlockFaceGoal(wall)))
        matches = (BlockFaceMatch(wall, 4),)
        rules = replace(PLACE, vertical_radius=0, max_placements=2)
        await self.corridor(gaps=(GAP, (FAR_WALL[0], 99, 0)), tool=False, support=1, end=DISTANT[0])
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertEqual(self.wire.sent, [])

        await self.corridor(gap=GAP, tool=False, support=1, end=DISTANT[0])
        plans = []
        pending = await self.arm_click(self.bot.navigate(goal, rules=rules, on_plan=plans.append))
        proof, = plans
        self.assertEqual((proof.status, proof.goal, proof.endpoint, proof.matches), ("found", goal, DISTANT, matches))
        self.assertEqual(proof.edits, (NavigationEdit("place", START, GAP, STONE_NAME),))
        await self.deliver(self.block(GAP, STONE))
        self.assertFalse(pending.done())
        self.assertEqual(plans, [proof])
        self.assertEqual(self.inventory._observed_stack(1).count, 1)
        await self.deliver(self.slot(0, slot=1))
        result = await asyncio.wait_for(pending, 8)
        self.assertEqual((result.status, result.stand_position, result.matches), ("reached", DISTANT, matches))
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.inventory._observed_stack(1).count, 0)

    async def test_place_needs_debit_even_when_world_receipt_arrives_first(self):
        await self.corridor(gap=GAP, support=1)
        plan = self.bot.plan_navigation(self.goal, rules=PLACE)
        self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("place", GAP)])
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE, timeout=0.6))
        await self.deliver(self.block(GAP, STONE))
        self.assertFalse(pending.done())
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), START)
        self.assertEqual((await asyncio.wait_for(pending, 1)).status, "unknown")
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.inventory._observed_stack(1).count, 1)

    async def test_place_uses_entity_bounds_and_allows_placement_after_exit(self):
        await self.corridor(gap=GAP, support=1)
        goal = FootGoal((1, 100, 0))
        await self.placement_villager(2.125)
        geometry = self.bot.observed_entity_geometry(42)
        self.assertIsNotNone(geometry.bounding_box)
        self.assertLess(geometry.bounding_box[0][0], 2)
        blocked = self.bot.plan_navigation(goal, rules=PLACE)
        self.assertEqual(blocked.edits, ())
        self.assertNotEqual(blocked.status, "found")
        self.assertEqual(self.wire.sent, [])

        await self.deliver(self.move_placement_villager(2.375))
        plan = self.bot.plan_navigation(goal, rules=PLACE)
        self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("place", GAP)])
        pending = await self.arm_click(self.bot.navigate(goal, rules=PLACE))
        await self.deliver(self.block(GAP, STONE), self.slot(0, slot=1))
        self.assertEqual((await asyncio.wait_for(pending, 3)).status, "reached")
        self.assertEqual(len(self.placement_clicks()), 1)

    async def test_place_uses_bedrock_float32_for_touching_entity_bounds(self):
        await self.corridor(gap=GAP, support=1)
        goal = FootGoal((1, 100, 0))
        await self.placement_villager(2.3)
        geometry = self.bot.observed_entity_geometry(42)
        self.assertLess(geometry.bounding_box[0][0], 2)
        self.assertEqual([edit.position for edit in self.bot.plan_navigation(goal, rules=PLACE).edits], [GAP])

        next_gap, next_goal = (2, 99, 0), FootGoal((2, 100, 0))
        await self.corridor(gap=next_gap, support=1)
        # At x=3, the endpoint and the observed center share the same float32 spacing on both sides.
        center_bits, = unpack("<I", pack("<f", 3.3))
        for offset in (-1, 0, 1):
            with self.subTest(endpoint_ulp_offset=offset):
                center, = unpack("<f", pack("<I", center_bits + offset))
                await self.deliver(self.move_placement_villager(center))
                plan = self.bot.plan_navigation(next_goal, rules=PLACE)
                self.assertEqual([edit.position for edit in plan.edits], [] if offset < 0 else [next_gap])
        self.assertEqual(self.wire.sent, [])

    async def test_place_ignores_a_spectator_with_retained_entity_bounds(self):
        await self.corridor(gap=GAP, support=1)
        self.observe_entities()
        b = self.b
        uuid = UUID(int=42)
        await self.deliver(
            b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
                action=b.PlayerListPacketType.ADD, uuid=uuid, id=41, name="Target",
            )]),
            b.AddPlayerPacket(
                runtime_id=42, uuid=uuid, name="Target", pos=b.Vec3(x=1.5, y=99, z=0.5),
                unpack=self.placement_actor_metadata(1.8),
                abilities_data=b.SerializedAbilitiesData(target_player=41), player_game_type=b.GameType.SURVIVAL,
            ),
        )
        goal = FootGoal((1, 100, 0))
        box = self.bot.observed_entity_geometry(42).bounding_box
        self.assertIsNotNone(box)
        self.assertEqual(self.bot.plan_navigation(goal, rules=PLACE).edits, ())

        await self.deliver(b.UpdatePlayerGameTypePacket(target_player=41, player_game_type=b.GameType.SPECTATOR))
        self.assertEqual(self.bot.observed_entity_geometry(42).bounding_box, box)
        self.assertEqual([edit.position for edit in self.bot.plan_navigation(goal, rules=PLACE).edits], [GAP])

        await self.deliver(b.UpdatePlayerGameTypePacket(target_player=41, player_game_type=b.GameType.SURVIVAL))
        self.assertEqual(self.bot.observed_entity_geometry(42).bounding_box, box)
        self.assertEqual(self.bot.plan_navigation(goal, rules=PLACE).edits, ())
        self.assertEqual(self.wire.sent, [])

    async def test_villager_entering_after_plan_stops_placement(self):
        await self.corridor(gap=GAP, support=1)
        await self.placement_villager(2.375)
        plans = []

        def occupy(plan):
            plans.append(plan)
            self.bot._entities._on_packet(self.bot.protocol.encode(self.move_placement_villager(2.125)))

        result = await self.bot.navigate(self.goal, rules=PLACE, on_plan=occupy)
        plan, = plans
        self.assertEqual([edit.position for edit in plan.edits], [GAP])
        self.assertNotEqual(result.status, "reached")
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))

    async def test_villager_entering_during_material_wait_stops_placement(self):
        await self.corridor(gap=GAP)
        await self.placement_villager(2.375)
        await self.deliver(self.slot(1, slot=17, item_id=STONE_ID, net_id=75, block_runtime_id=STONE))
        transfers = self.reply_to_inventory_transfers()
        send = self.packets.send

        async def occupy_after_request(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.ItemStackRequestPacket):
                await self.deliver(self.move_placement_villager(2.125))

        self.packets.send = occupy_after_request
        result = await self.bot.navigate(self.goal, rules=PLACE)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(transfers, [(17, 1)])
        self.assertEqual(self.inventory._observed_stack(1).count, 1)
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))

    async def test_villager_entering_after_slot_selection_stops_the_click(self):
        await self.corridor(gap=GAP, support=1)
        await self.placement_villager(2.375)
        send = self.packets.send

        async def occupy_after_selection(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.MobEquipmentPacket):
                await self.deliver(self.move_placement_villager(2.125))

        self.packets.send = occupy_after_selection
        result = await self.bot.navigate(self.goal, rules=PLACE)
        self.assertNotEqual(result.status, "reached")
        self.assertEqual(len(self.equipment_packets()), 1)
        self.assertEqual(self.placement_clicks(), [])
        self.assertEqual(self.inventory.selected_slot, 1)

    async def test_place_accepts_both_receipts_during_successful_write(self):
        await self.corridor(gap=GAP, tool=False, support=1)
        click_entered = asyncio.Event()
        click_return = asyncio.Event()
        b = self.b
        original_send = self.packets.send

        async def send(packet, **kwargs):
            if not isinstance(packet, b.InventoryTransactionPacket):
                await original_send(packet, **kwargs)
                return

            async def receive_before_return():
                await self.deliver(self.slot(0, slot=1), self.block(GAP, STONE))
                click_entered.set()
                await click_return.wait()

            self.wire.before_send = receive_before_return
            try:
                await original_send(packet, **kwargs)
            finally:
                self.wire.before_send = None

        self.packets.send = send
        pending = asyncio.create_task(self.bot.navigate(self.goal, rules=PLACE))
        self.addAsyncCleanup(self.stop_task, pending)
        await asyncio.wait_for(click_entered.wait(), 3)
        self.assertFalse(pending.done())
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), START)
        click_return.set()
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.inventory._observed_stack(1).count, 0)

    async def test_combined_route_replans_between_placement_and_dig(self):
        self.enterContext(ManualClock().patch_movement())
        await self.corridor(obstacle=OBSTACLE, gap=GAP, support=1)
        rules = replace(DIG, max_placements=1)
        plans = []
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=rules, on_plan=plans.append))
        mining = asyncio.Event()
        stationary = asyncio.get_running_loop().create_future()

        def observe(packet_id):
            if self.mining_actions():
                mining.set()
            elif packet_id == self.b.PlayerAuthInputPacket.ID and not stationary.done():
                stationary.set_result(self.wire.sent[-1])

        unsubscribe = self.packets.subscribe_sent(observe)
        try:
            frame = await asyncio.wait_for(stationary, 1)
            self.assertEqual((frame.move.x, frame.move.y), (0, 0))
            self.assertEqual(self.movement._foot_cell((frame.pos.x, frame.pos.y, frame.pos.z)), START)
            await self.deliver(self.block(GAP, STONE), self.slot(0, slot=1))
            await asyncio.wait_for(mining.wait(), 3)
        finally:
            unsubscribe()
        self.assertEqual(self.inventory.selected_slot, 0)
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual([[edit.kind for edit in plan.edits] for plan in plans], [["place", "dig"], ["dig"], []])
        self.assertEqual([plan.rules for plan in plans], [rules] * 3)

    async def test_placement_wait_uses_remaining_frame_budget_without_retrying(self):
        await self.corridor(gap=GAP, support=1)
        result = await self.bot.navigate(self.goal, rules=PLACE, ticks=1)
        frames = [frame for frame in self.wire.sent if isinstance(frame, self.b.PlayerAuthInputPacket)]
        self.assertEqual((result.status, result.frames, len(self.placement_clicks()), len(frames)),
                         ("unknown", 0, 1, 1))
        self.assertEqual((frames[0].move.x, frames[0].move.y), (0, 0))

    async def test_plan_callback_cancellation_prevents_the_first_edit_packet(self):
        await self.corridor(gap=GAP, support=1)

        def cancel_at_stance(plan):
            edit, = plan.edits
            self.assertEqual((edit.kind, edit.stance), ("place", START))
            asyncio.current_task().cancel()

        async def cancel_then_reuse():
            with self.assertRaises(asyncio.CancelledError):
                await self.bot.navigate(self.goal, rules=PLACE, on_plan=cancel_at_stance)
            self.assertEqual(self.wire.sent, [])
            self.assertFalse(self.movement._action_lock.locked())

            result = await self.bot.navigate(self.goal, rules=PLACE, ticks=1)
            self.assertEqual((result.status, len(self.placement_clicks())), ("unknown", 1))

        await asyncio.wait_for(cancel_then_reuse(), 2)

    async def test_stop_and_cancel_drain_mining_release(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                await self.corridor(obstacle=OBSTACLE)
                pending = await self.arm_mining()
                if cancel:
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(pending, 1)
                else:
                    await asyncio.wait_for(self.movement.stop_moving(), 1)
                    self.assertEqual((await pending).status, "stopped")
                self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                                 ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                self.assertFalse(self.blocks._mining_lock.locked())
                self.assertFalse(self.movement._action_lock.locked())

    async def test_close_drains_inflight_placement(self):
        self.enterContext(ManualClock().patch_movement())
        await self.corridor(gap=GAP, support=1)
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE))
        await asyncio.wait_for(self.bot.close(), 1)
        self.assertEqual((await pending).status, "stopped")
        self.assertIsNone(self.movement._navigation_edit)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(len(self.placement_clicks()), 1)

    async def test_confirmed_dig_leaves_no_budget_for_new_obstacle(self):
        await self.corridor(obstacle=OBSTACLE)
        pending = await self.arm_mining()
        await self.deliver(self.block((3, 100, 0), STONE), self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertIn(result.status, ("unreachable", "unknown"))
        starts = [action for action in self.mining_actions() if action.player_action_type.name == "START_DESTROY_BLOCK"]
        self.assertEqual(len(starts), 1)

    async def test_suffix_blocked_by_plan_callback_prevents_both_edits(self):
        for rules, terrain in ((DIG, {"obstacle": OBSTACLE}), (PLACE, {"gap": GAP, "support": 1})):
            with self.subTest(rules=rules):
                await self.corridor(**terrain)
                plans = []

                def block_suffix(plan):
                    plans.append(plan)
                    packet = self.block((3, 100, 0), STONE)
                    self.blocks._on_packet(self.bot.protocol.encode(packet))

                result = await self.bot.navigate(self.goal, rules=rules, on_plan=block_suffix)
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertEqual(len(plans), 1)
                self.assertTrue(plans[0].edits)
                self.assertGreater(result.expanded, plans[0].expanded)
                self.assertEqual(self.mining_actions(), [])
                self.assertEqual(self.placement_clicks(), [])
                self.assertEqual(self.equipment_packets(), [])

    async def test_edit_revalidation_cannot_exceed_the_navigation_expansion_budget(self):
        await self.corridor(obstacle=OBSTACLE)
        initial = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual(initial.status, "found")
        self.assertTrue(initial.edits)
        rules = replace(DIG, max_expansions=initial.expanded)
        events = []

        def invalidate_observations(_):
            packet = self.block((3, 100, 0), STONE)
            self.blocks._on_packet(self.bot.protocol.encode(packet))

        result = await self.bot.navigate(self.goal, rules=rules, on_plan=invalidate_observations, on_event=events.append)
        self.assertEqual((result.status, result.expanded), ("budget", rules.max_expansions))
        self.assertEqual([(event.plan.status, event.adopted) for event in events if event.kind == "plan"],
                         [("found", True), ("budget", False)])
        self.assertEqual(self.mining_actions(), [])

    async def test_entity_entering_edit_stance_makes_the_dig_unnecessary(self):
        await self.corridor(obstacle=OBSTACLE)
        entities = self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        b = self.b
        actor_id, runtime_id = 41, 42
        entities._on_packet(self.bot.protocol.encode(b.AddActorPacket(
            entity_id=actor_id, runtime_id=runtime_id, actor_type="minecraft:villager_v2",
            pos=b.Vec3(x=4.5, y=100, z=0.5),
        )))
        goal = EntityNearGoal(actor_id, 0.1)
        plans = []

        def move_target(plan):
            plans.append(plan)
            if plan.edits:
                stance = plan.edits[0].stance
                entities._on_packet(self.bot.protocol.encode(b.MoveActorDeltaPacket(
                    move_data=b.MoveActorDeltaData(runtime_id=runtime_id, new_position_x=stance[0] + 0.5),
                )))

        result = await self.bot.navigate(goal, rules=DIG, on_plan=move_target)
        self.assertEqual(result.status, "reached")
        self.assertEqual([len(plan.edits) for plan in plans], [1, 0])
        self.assertEqual(result.stand_position, plans[0].edits[0].stance)
        self.assertEqual(self.mining_actions(), [])

    async def test_follow_target_death_drains_an_active_mining_action(self):
        await self.corridor(obstacle=OBSTACLE)
        entities = self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        entities.start()
        b = self.b
        await self.deliver(b.AddActorPacket(entity_id=41, runtime_id=42, actor_type="minecraft:villager_v2",
                                           pos=b.Vec3(x=4.5, y=100, z=0.5)))
        started = asyncio.Event()
        unsubscribe = self.packets.subscribe_sent(lambda _: started.set() if self.mining_actions() else None)
        pending = asyncio.create_task(self.bot.navigate(EntityNearGoal(41, 0.1), rules=DIG, follow=True))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(started.wait(), 3)
        finally:
            unsubscribe()

        cutoff = len(self.wire.sent)
        await self.deliver(b.ActorEventPacket(runtime_id=42, event_id=b.ActorEvent.DEATH, data=0))
        self.assertEqual((await asyncio.wait_for(pending, 1)).status, "unknown")
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertTrue(all(not (p.move.x or p.move.y) for p in self.wire.sent[cutoff:]
                            if isinstance(p, b.PlayerAuthInputPacket)))
        self.assertFalse(self.blocks._mining_lock.locked())
        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(entities._health_observers, [])

    async def test_refuses_unavailable_tool_and_does_not_take_over_independent_mining(self):
        await self.corridor(obstacle=OBSTACLE, tool=False)
        result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertEqual(self.wire.sent, [])
        await self.corridor(obstacle=OBSTACLE)
        await self.bot.start_mining(OBSTACLE, face=4)
        result = await asyncio.wait_for(self.bot.navigate(self.goal, rules=DIG), 2)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()], ["START_DESTROY_BLOCK"])
        self.assertEqual(self.blocks.mining_target.position, OBSTACLE)

    async def test_observed_ability_refusal_prevents_edits(self):
        self.bot._player_state = SimpleNamespace(abilities=PlayerAbilities(
            abilities_set=(1 << int(self.b.AbilitiesIndex.BUILD)) | (1 << int(self.b.AbilitiesIndex.MINE)),
        ))
        try:
            cases = (
                (self.goal, DIG, {"obstacle": OBSTACLE}, "mine_permission"),
                (FootGoal(DISTANT), replace(DIG, vertical_radius=0),
                 {"obstacle": OBSTACLE, "end": DISTANT[0]}, "mine_permission"),
                (self.goal, PLACE, {"gap": GAP, "support": 1}, "build_permission"),
            )
            for goal, rules, terrain, reason in cases:
                with self.subTest(goal=goal, rules=rules):
                    await self.corridor(**terrain)
                    plan = self.bot.plan_navigation(goal, rules=rules)
                    self.assertIn(plan.status, ("unreachable", "unknown"))
                    self.assertEqual(plan.edits, ())
                    result = await self.bot.navigate(goal, rules=rules)
                    self.assertEqual((result.status, result.reason), ("rejected", reason))
                    self.assertEqual(self.wire.sent, [])
            await self.corridor()
            walking = await self.bot.navigate(self.goal, rules=replace(DIG, max_placements=1))
            self.assertEqual((walking.status, walking.reason, walking.stand_position), ("reached", None, DESTINATION))
            self.assertEqual((self.mining_actions(), self.placement_clicks(), self.equipment_packets()), ([], [], []))
            await self.corridor(obstacle=OBSTACLE, tool=False)
            shortage = await self.bot.navigate(self.goal, rules=DIG)
            self.assertIn(shortage.status, ("unreachable", "unknown"))
            self.assertIsNone(shortage.reason)
            self.assertEqual(self.wire.sent, [])
        finally:
            self.bot._player_state = None

    async def test_permission_revoked_before_edit_keeps_equipment_unchanged(self):
        await self.corridor(gap=GAP, support=1)

        def revoke(_plan):
            self.bot._player_state = SimpleNamespace(
                abilities=PlayerAbilities(abilities_set=1 << int(self.b.AbilitiesIndex.BUILD)),
            )

        try:
            result = await self.bot.navigate(self.goal, rules=PLACE, on_plan=revoke)
        finally:
            self.bot._player_state = None
        self.assertEqual((result.status, result.reason), ("rejected", "build_permission"))
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))
        self.assertEqual(self.inventory.selected_slot, 0)

    async def test_unknown_secondary_layer_keeps_dig_prospective_and_sends_nothing(self):
        await self.corridor(obstacle=OBSTACLE, unknown_secondary=OBSTACLE)
        plan = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual((plan.status, plan.edits), ("unknown", ()))
        result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(self.wire.sent, [])

    async def test_carried_tool_swaps_into_a_full_hotbar_without_losing_displaced_item(self):
        self.enterContext(ManualClock().patch_movement())
        await self.corridor(obstacle=OBSTACLE, tool=False)
        full = [self.slot(1, slot=index, item_id=OTHER_ITEM_ID, net_id=index + 101).item for index in range(36)]
        full[35] = self.slot(1, item_id=PICKAXE_ID, net_id=500, block_runtime_id=0).item
        await self.deliver(self.b.InventoryContentPacket(inventory_id=self.b.ContainerID.INVENTORY, slots=full))
        displaced = self.inventory._observed_stack(0)
        tool = self.inventory._observed_stack(35)
        plan = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual([edit.kind for edit in plan.edits], ["dig"])
        self.assertEqual(self.wire.sent, [])
        swaps = self.reply_to_inventory_transfers()
        pending = await self.arm_mining()
        self.assertEqual(swaps, [(35, 0)])
        self.assertEqual(self.inventory._observed_stack(35), displaced)
        self.assertEqual(self.inventory._observed_stack(0), tool)
        equip, = self.equipment_packets()
        self.assertEqual((equip.selected_slot, equip.item.id, equip.item.net_id_variant), (0, PICKAXE_ID, tool.net_id))
        self.assertIsNone(self.containers.window)
        await self.deliver(self.block(OBSTACLE))
        self.assertEqual((await asyncio.wait_for(pending, 3)).status, "reached")

    async def test_two_carried_stacks_count_toward_plan_and_existing_hotbar_takes_priority(self):
        self.enterContext(ManualClock().patch_movement())
        await self.corridor(gaps=(GAP, (3, 99, 0)))
        rules = replace(PLACE, max_placements=2)
        await self.deliver(self.slot(1, slot=10, item_id=STONE_ID, net_id=71, block_runtime_id=STONE))
        self.assertNotEqual(self.bot.plan_navigation(self.goal, rules=rules).status, "found")
        await self.deliver(self.slot(1, slot=34, item_id=STONE_ID, net_id=72, block_runtime_id=STONE))
        self.assertEqual([edit.kind for edit in self.bot.plan_navigation(self.goal, rules=rules).edits],
                         ["place", "place"])
        self.assertEqual(self.wire.sent, [])
        await self.corridor(gap=GAP, support=1)
        swaps = self.reply_to_inventory_transfers()
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE))
        self.assertEqual(swaps, [])
        await self.deliver(self.block(GAP, STONE), self.slot(0, slot=1))
        self.assertEqual((await asyncio.wait_for(pending, 3)).status, "reached")

    async def test_carried_support_uses_empty_hotbar_alongside_unrelated_request(self):
        await self.corridor(gap=GAP)
        await self.deliver(self.slot(1, slot=32, item_id=STONE_ID, net_id=73, block_runtime_id=STONE),
                           self.slot(1, slot=20, item_id=OTHER_ITEM_ID, net_id=74),
                           self.slot(0, slot=21))
        sent = asyncio.Event()
        unsubscribe = self.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == self.b.ItemStackRequestPacket.ID else None,
        )
        unrelated = asyncio.create_task(self.inventory.move_item(20, 21))
        self.addAsyncCleanup(self.stop_task, unrelated)
        try:
            await asyncio.wait_for(sent.wait(), 1)
        finally:
            unsubscribe()
        transfers = self.reply_to_inventory_transfers()
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE))
        self.assertEqual(transfers, [(32, 1)])
        self.assertFalse(unrelated.done())
        self.assertEqual(self.inventory._observed_stack(32).count, 0)
        self.assertEqual(self.inventory._observed_stack(0).item_id, PICKAXE_ID)
        click, = self.placement_clicks()
        self.assertEqual((click.variant_transaction.slot, click.variant_transaction.item.net_id_variant,
                          click.variant_transaction.item.block_runtime_id), (1, 1073, STONE))
        await self.deliver(self.block(GAP, STONE), self.slot(0, slot=1))
        self.assertEqual((await asyncio.wait_for(pending, 3)).status, "reached")

    async def test_move_missing_source_receipt_does_not_select_or_place(self):
        await self.corridor(gap=GAP)
        await self.deliver(self.slot(1, slot=17, item_id=STONE_ID, net_id=75, block_runtime_id=STONE))
        transfers = self.reply_to_inventory_transfers(partial=True)
        result = await self.bot.navigate(self.goal, rules=PLACE)
        self.assertEqual((result.status, result.reason), ("unknown", None))
        self.assertEqual(transfers, [(17, 1)])
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))
        self.assertTrue(self.inventory._main_transfer_slot_is_unconfirmed(1))
        self.assertTrue(self.inventory._main_transfer_slot_is_unconfirmed(17))
        self.assertIsNone(self.containers.window)

    async def test_partial_amount_receipt_does_not_retry_the_move(self):
        await self.corridor(gap=GAP)
        await self.deliver(self.slot(2, slot=17, item_id=STONE_ID, net_id=75, block_runtime_id=STONE))
        transfers = self.reply_to_inventory_transfers(moved_count=1)
        result = await self.bot.navigate(self.goal, rules=PLACE)
        self.assertEqual((result.status, result.reason), ("unknown", None))
        self.assertEqual(transfers, [(17, 1)])
        self.assertEqual((self.inventory._observed_stack(17).count, self.inventory._observed_stack(1).count), (1, 1))
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))

    async def test_matched_move_rejection_distinguishes_a_missing_verdict(self):
        send = self.packets.send
        for verdict, expected in (("ERROR", ("rejected", "inventory_move:ERROR")), (None, ("unknown", None))):
            with self.subTest(verdict=verdict):
                await self.corridor(gap=GAP)
                await self.deliver(self.slot(1, slot=18, item_id=STONE_ID, net_id=76, block_runtime_id=STONE))
                transfers = self.reply_to_inventory_transfers(verdict=verdict)
                try:
                    result = await self.bot.navigate(self.goal, rules=PLACE, timeout=0.8)
                finally:
                    self.packets.send = send
                self.assertEqual((result.status, result.reason), expected)
                self.assertEqual(transfers, [(18, 1)])
                self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))

    async def confirm_inventory_move(self, *, source, destination, net_id):
        b = self.b
        request_packet, = (packet for packet in self.wire.sent if isinstance(packet, b.ItemStackRequestPacket))
        request, = request_packet.requests
        action, = request.actions
        self.assertEqual((int(action.source.slot), int(action.destination.slot)), (source, destination))
        await self.deliver(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=action.source.full_container_name,
                slots=[
                    b.ItemStackResponseSlotInfo(slot=source, requested_slot=source, amount=0),
                    b.ItemStackResponseSlotInfo(slot=destination, requested_slot=destination, amount=action.amount,
                                                item_stack_net_id=b.ItemStackNetId(raw_id=net_id)),
                ],
            )],
        )]))

    async def test_resource_move_write_error_preserves_the_late_inventory_receipt(self):
        await self.corridor(gap=GAP)
        await self.deliver(self.slot(1, slot=19, item_id=STONE_ID, net_id=75, block_runtime_id=STONE))
        self.reply_to_inventory_transfers(verdict=None)
        send = self.wire.send

        async def fail_after_request(batch):
            await send(batch)
            if isinstance(self.wire.sent[-1], self.b.ItemStackRequestPacket):
                raise OSError("resource move transport failed after sending")

        with patch.object(self.wire, "send", fail_after_request):
            result = await self.bot.navigate(self.goal, rules=PLACE)

        self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", 0, None))
        self.assertEqual((self.equipment_packets(), self.mining_actions(), self.placement_clicks()), ([], [], []))
        self.assertIsNone(self.containers.window)
        self.assertTrue(self.inventory._main_transfer_slot_is_unconfirmed(1))
        self.assertTrue(self.inventory._main_transfer_slot_is_unconfirmed(19))

        await self.confirm_inventory_move(source=19, destination=1, net_id=1075)
        self.assertEqual(self.inventory._observed_stack(19).count, 0)
        self.assertEqual(self.inventory._observed_stack(1).net_id, 1075)
        self.assertEqual((self.equipment_packets(), self.mining_actions(), self.placement_clicks()), ([], [], []))

    async def test_stop_drains_navigation_while_resource_move_is_unconfirmed(self):
        await self.corridor(gap=GAP)
        await self.deliver(self.slot(1, slot=19, item_id=STONE_ID, net_id=75, block_runtime_id=STONE))
        transfers = self.reply_to_inventory_transfers(verdict=None)
        sent = asyncio.Event()
        unsubscribe = self.packets.subscribe_sent(
            lambda packet_id: sent.set() if packet_id == self.b.ItemStackRequestPacket.ID else None,
        )
        pending = asyncio.create_task(self.bot.navigate(self.goal, rules=PLACE))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(sent.wait(), 1)
        finally:
            unsubscribe()
        await asyncio.wait_for(self.bot.stop_moving(), 1)
        self.assertEqual((await pending).status, "stopped")
        self.assertEqual(transfers, [(19, 1)])
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))
        self.assertIsNone(self.containers.window)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertFalse(self.bot.plan_navigation(self.goal, rules=PLACE).edits)
        await self.confirm_inventory_move(source=19, destination=1, net_id=1075)
        self.assertEqual(self.inventory._observed_stack(19).count, 0)
        self.assertEqual(self.inventory._observed_stack(1).net_id, 1075)
        self.assertEqual((self.equipment_packets(), self.placement_clicks()), ([], []))

    async def test_independent_miner_keeps_its_selected_slot(self):
        await self.corridor(obstacle=OBSTACLE, tool=False)
        await self.deliver(self.slot(1, slot=2, item_id=PICKAXE_ID, net_id=77, block_runtime_id=0))
        await self.bot.start_mining(OBSTACLE, face=4)
        result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(self.equipment_packets(), [])
        self.assertEqual(self.inventory.selected_slot, 0)
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()], ["START_DESTROY_BLOCK"])

    async def test_losing_held_tool_during_dig_releases_it(self):
        await self.corridor(obstacle=OBSTACLE)
        pending = await self.arm_mining()
        await self.deliver(self.slot(0))
        self.assertEqual((await asyncio.wait_for(pending, 1)).status, "unknown")
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                         ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
        self.assertIsNone(self.blocks.mining_target)
