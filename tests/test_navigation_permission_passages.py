"""Exercise navigation passage permissions through the public Bot entry points."""

import asyncio
from itertools import product
from unittest.mock import patch

from endpilot import BlockRef, FootGoal, NavigationRules
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, vanilla_block_state_from_properties
from endpilot.movement import Movement
from endpilot.protocol import write_batch
from test_placement import _PlacementHarness
import test_navigation_passages as passages


class NavigationPermissionPassageTests(_PlacementHarness):
    corridor = passages.NavigationPassageTests.corridor
    pressure_corridor = passages.NavigationPassageTests.pressure_corridor
    clicks = passages.NavigationPassageTests.clicks
    receipts = passages.NavigationPassageTests.receipts

    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        movement._gap_jump_allowed = lambda: True
        self.blocks._player_game_type = "SURVIVAL"
        self.bot._movement = self.blocks.movement = self.containers.movement = self.movement = movement
        self.bot._inventory = self.inventory
        self.bot._creative.close = lambda: None
        self.addAsyncCleanup(self.bot.close)

    async def test_broad_permission_opens_and_restores_observed_manual_passages(self):
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True, max_digs=0, max_placements=0)
        closed_gate = passages.gate(False, "east")
        open_gate = passages.gate(True, "east")
        for closed, opened, upper in (
            (passages.WOOD_CLOSED, passages.WOOD_OPEN, passages.WOOD_UPPER),
            (closed_gate, open_gate, HASHED_AIR_RUNTIME_ID),
        ):
            with self.subTest(closed=closed):
                await self.corridor(closed, upper)
                plan = self.bot.plan_navigation(passages.GOAL, rules=rules)
                self.assertEqual((plan.status, [action.position for action in plan.passages]),
                                 ("found", [passages.LOWER]))
                self.assertFalse(self.wire.sent)
                with self.receipts(opened, closed):
                    result = await self.bot.navigate(passages.GOAL, rules=rules)
                self.assertEqual((result.status, result.stand_position), ("reached", passages.GOAL.position))
                self.assertEqual(len(self.clicks()), 2)
                self.assertEqual(self.bot.observed_block_state(passages.LOWER).runtime_id, closed)

    async def test_broad_permission_can_open_a_door_first_observed_after_requesting_terrain(self):
        b = self.b
        door, upper, goal = (16, 100, 5), (16, 101, 5), FootGoal((18, 100, 5))
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True, max_digs=0, max_placements=0)
        initial = []
        for x, y, z in product(range(13, 16), range(98, 104), range(4, 7)):
            block = HASHED_AIR_RUNTIME_ID if x >= 14 and y in (100, 101) and z == 5 else passages.STONE
            initial.extend((self.block((x, y, z), block), self.block((x, y, z), layer=1)))
        await self.deliver(
            *initial, *(self.slot(0, slot=i) for i in range(9)),
            b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=0, client_request_sub_chunk_limit=-1),
            b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=14.5, y=101.62, z=5.5), on_ground=True),
        )
        self.wire.sent.clear()
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown")
        self.assertIsNone(self.bot.observed_block_state(door))
        with self.receipts(passages.WOOD_OPEN, passages.WOOD_CLOSED, lower=door):
            send = self.packets.send

            async def reply(packet, **kwargs):
                await send(packet, **kwargs)
                if isinstance(packet, b.SubChunkRequestPacket):
                    self.assertEqual(len(self.wire.sent), 1)
                    cells = [(x, y, z) for x, y, z in product(range(16, 20), (99, 100, 101), range(4, 7))
                             if y == 99 or z != 5 or x == 19]
                    await self.deliver(
                        b.SubChunkPacket(dimension_type=0, center_pos=b.SubChunkPos(x=1, y=6, z=0),
                                         sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                                             sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                                             result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                                         )]),
                        *(self.block(cell, passages.STONE) for cell in cells),
                        self.block(door, passages.WOOD_CLOSED), self.block(upper, passages.WOOD_UPPER),
                    )

            with patch.object(self.packets, "send", reply):
                result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual(len(self.clicks()), 2)
        self.assertEqual(self.bot.observed_block_state(door).runtime_id, passages.WOOD_CLOSED)

    async def test_exclusion_overrides_all_click_permissions_but_preserves_an_open_door(self):
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True, open_passages=(passages.LOWER,),
                                excluded_passages=(passages.LOWER,), max_digs=0, max_placements=0)
        await self.corridor()
        self.assertEqual(self.bot.plan_navigation(passages.GOAL, rules=rules).status, "unreachable")
        self.assertEqual((await self.bot.navigate(passages.GOAL, rules=rules)).status, "unreachable")
        self.assertFalse(self.clicks())

        await self.deliver(self.block(passages.LOWER, passages.WOOD_OPEN))
        plan = self.bot.plan_navigation(passages.GOAL, rules=rules)
        self.assertEqual((plan.status, plan.passages), ("found", ()))
        result = await self.bot.navigate(passages.GOAL, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", passages.GOAL.position))
        self.assertFalse(self.clicks())
        self.assertEqual(self.bot.observed_block_state(passages.LOWER).runtime_id, passages.WOOD_OPEN)

    async def test_exclusion_rejects_a_paired_plate_even_when_the_door_is_open(self):
        plate, _, _ = await self.pressure_corridor()
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True,
                                pressure_passages=((plate, passages.LOWER),), excluded_passages=(passages.LOWER,),
                                max_digs=0, max_placements=0)
        for door in (passages.WOOD_CLOSED, passages.WOOD_OPEN):
            with self.subTest(door=door):
                await self.deliver(self.block(passages.LOWER, door))
                plan = self.bot.plan_navigation(passages.GOAL, rules=rules)
                self.assertEqual((plan.status, plan.passages), ("unreachable", ()))
                result = await self.bot.navigate(passages.GOAL, rules=rules)
                self.assertEqual((result.status, result.frames), ("unreachable", 0))
                self.assertFalse(self.clicks())
                self.assertEqual(self.bot.observed_block_state(passages.LOWER).runtime_id, door)

    async def diagonal_pressure(self, *, start_x=.5):
        b = self.b
        pad, door = (1, 100, 0), (2, 100, 0)
        plate = vanilla_block_state_from_properties(
            "minecraft:spruce_pressure_plate", {"redstone_signal": 0}, hashed=True,
        ).runtime_id
        terrain = [self.block((x, y, z), passages.STONE if y == 99 and layer == 0 else HASHED_AIR_RUNTIME_ID,
                              layer=layer)
                   for x, y, z, layer in product(range(-1, 5), range(99, 104), range(-1, 5), (0, 1))]
        await self.deliver(*terrain, self.block(door, passages.WOOD_CLOSED),
                           self.block((2, 101, 0), passages.WOOD_UPPER),
                           b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=start_x, y=101.62, z=.5), on_ground=True))
        self.wire.sent.clear()
        rules = NavigationRules(vertical_radius=0, pressure_passages=((pad, door),), excluded_passages=(door,),
                                allow_sprinting=False, allow_parkour=False, max_digs=0, max_placements=0)
        return FootGoal((3, 100, 3)), rules, pad, plate

    async def test_excluded_plate_present_at_planning_can_be_bypassed_without_footprint_contact(self):
        b = self.b
        goal, rules, pad, plate = await self.diagonal_pressure()
        await self.deliver(self.block(pad, plate))
        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.passages), ("found", ()))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        for frame in self.wire.sent:
            if isinstance(frame, b.PlayerAuthInputPacket):
                x, z = frame.pos.x, frame.pos.z
                self.assertTrue(x + .3 <= pad[0] or x - .3 >= pad[0] + 1
                                or z + .3 <= pad[2] or z - .3 >= pad[2] + 1)
        self.assertFalse(self.clicks())

    async def test_excluded_plate_appearing_before_diagonal_submission_blocks_the_frame(self):
        b = self.b
        goal, rules, pad, plate = await self.diagonal_pressure()
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "found")
        attempts = []
        rejected = None
        send = self.packets.send

        async def install_before_submission(packet, **kwargs):
            nonlocal rejected
            if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                attempts.append(packet.client_tick)
                if len(attempts) == 4:
                    rejected = packet
                    await self.deliver(self.block(pad, plate))
            await send(packet, **kwargs)

        with patch.object(self.packets, "send", install_before_submission):
            result = await self.bot.navigate(goal, rules=rules)
        self.assertIsNotNone(rejected)
        self.assertGreater(rejected.pos.x + .3, pad[0])
        self.assertLess(rejected.pos.z - .3, pad[2] + 1)
        frames = [p for p in self.wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
        self.assertEqual([p.client_tick for p in frames if p.move.x or p.move.y], attempts[:3])
        self.assertEqual((result.status, result.frames), ("unknown", 3))
        self.assertTrue(all(not (p.pos_delta.x or p.pos_delta.y or p.pos_delta.z) for p in frames[3:]))
        self.assertFalse(self.clicks())

    async def test_excluded_plate_on_only_the_diagonal_braking_tail_blocks_submission(self):
        b = self.b
        goal, rules, pad, plate = await self.diagonal_pressure()
        send = self.packets.send
        attempted = []

        async def install_before_submission(packet, **kwargs):
            if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                attempted.append(packet)
                if len(attempted) == 2:
                    await self.deliver(self.block(pad, plate))
            await send(packet, **kwargs)

        with patch.object(self.packets, "send", install_before_submission):
            await self.bot.navigate(goal, rules=rules)
        first, rejected, *_ = attempted
        stop_x = first.pos.x + rejected.pos_delta.x / (1 - .546)
        self.assertLess(rejected.pos.x + .3, pad[0])
        self.assertGreater(stop_x + .3, pad[0])
        self.assertFalse(any(isinstance(p, b.PlayerAuthInputPacket) and p.client_tick == rejected.client_tick
                             for p in self.wire.sent))
        self.assertFalse(self.clicks())

    async def test_excluded_plate_appearing_during_neutral_release_blocks_predicted_drift(self):
        b = self.b
        goal, rules, pad, plate = await self.diagonal_pressure(start_x=.58)
        send = self.packets.send
        stopped = rejected = None

        async def install_before_submission(packet, **kwargs):
            nonlocal stopped, rejected
            if isinstance(packet, b.PlayerAuthInputPacket):
                if (packet.move.x or packet.move.y) and stopped is None:
                    await send(packet, **kwargs)
                    stopped = asyncio.create_task(self.bot.stop_moving())
                    await asyncio.sleep(0)
                    return
                if not (packet.move.x or packet.move.y) and packet.pos_delta.x and rejected is None:
                    rejected = packet
                    await self.deliver(self.block(pad, plate))
            await send(packet, **kwargs)

        with patch.object(self.packets, "send", install_before_submission):
            result = await self.bot.navigate(goal, rules=rules)
        self.assertIsNotNone(stopped)
        await stopped
        self.assertEqual((result.status, result.frames), ("stopped", 1))
        self.assertIsNotNone(rejected)
        frames = [p for p in self.wire.sent if isinstance(p, b.PlayerAuthInputPacket)]
        self.assertLess(rejected.pos.x + .3, pad[0])
        self.assertGreater(frames[0].pos.x + rejected.pos_delta.x / (1 - .546) + .3, pad[0])
        self.assertTrue(all(not (p.move.x or p.move.y or p.pos_delta.x or p.pos_delta.y or p.pos_delta.z)
                            for p in frames[1:]))
        self.assertFalse(self.clicks())

    async def test_broad_permission_does_not_click_a_trapdoor_or_iron_door(self):
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True, max_digs=0, max_placements=0)
        trapdoor = vanilla_block_state_from_properties(
            "minecraft:trapdoor", {"direction": 3, "open_bit": 0, "upside_down_bit": 1}, hashed=True,
        ).runtime_id
        await self.corridor()
        iron = [vanilla_block_state_from_properties(
            "minecraft:iron_door", self.bot.observed_block_state(cell).properties, hashed=True,
        ).runtime_id for cell in (passages.LOWER, passages.UPPER)]
        for lower, upper in ((trapdoor, HASHED_AIR_RUNTIME_ID), tuple(iron)):
            with self.subTest(lower=lower):
                await self.corridor(lower, upper)
                plan = self.bot.plan_navigation(passages.GOAL, rules=rules)
                self.assertEqual(plan.passages, ())
                await self.bot.navigate(passages.GOAL, rules=rules)
                self.assertFalse(self.clicks())

    async def test_broad_permission_does_not_reopen_a_door_taken_over_during_the_route(self):
        await self.corridor()
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True, max_digs=0, max_placements=0)
        events = []

        def observe(event):
            events.append(event)
            if event.passage_phase == "opened":
                packets = (self.block(passages.LOWER, passages.WOOD_CLOSED),
                           *(self.block((x, y, 1)) for x, y in product(range(5), (100, 101))))
                self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in packets))

        with self.receipts(passages.WOOD_OPEN):
            result = await self.bot.navigate(passages.GOAL, rules=rules, timeout=8, on_event=observe)
        self.assertEqual((result.status, result.stand_position), ("reached", passages.GOAL.position))
        self.assertIn("external_change", [event.passage_phase for event in events])
        self.assertEqual(len(self.clicks()), 1)
        self.assertEqual(self.bot.observed_block_state(passages.LOWER).runtime_id, passages.WOOD_CLOSED)

    async def test_qualified_exclusion_applies_only_in_the_named_dimension(self):
        rules = NavigationRules(vertical_radius=0, allow_open_doors=True,
                                excluded_passages=(BlockRef("minecraft:nether", passages.LOWER),),
                                max_digs=0, max_placements=0)
        await self.corridor()
        self.assertEqual(self.bot.plan_navigation(passages.GOAL, rules=rules).status, "found")
        with self.receipts(passages.WOOD_OPEN, passages.WOOD_CLOSED):
            result = await self.bot.navigate(passages.GOAL, rules=rules)
        self.assertEqual((result.status, len(self.clicks())), ("reached", 2))

        await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
        await self.corridor()
        self.assertEqual(self.bot.plan_navigation(passages.GOAL, rules=rules).status, "unreachable")
        result = await self.bot.navigate(passages.GOAL, rules=rules)
        self.assertEqual((result.status, result.frames), ("unreachable", 0))
        self.assertFalse(self.clicks())

    async def test_queued_navigation_cannot_rebind_legacy_passage_coordinates_after_a_transfer(self):
        await self.corridor()
        rules = NavigationRules(vertical_radius=0, open_passages=(passages.LOWER,), max_digs=0, max_placements=0)
        started = asyncio.Event()
        async with self.movement._action_lock:
            task = asyncio.create_task(self.bot.navigate(
                passages.GOAL, rules=rules, on_event=lambda e: started.set() if e.kind == "started" else None,
            ))
            await asyncio.wait_for(started.wait(), 1)
            # Model the new dimension already being ready when the queued action acquires its lock.
            await self.deliver(self.b.ChangeDimensionPacket(dimension_id=1))
            await self.corridor()
        result = await asyncio.wait_for(task, 2)
        self.assertEqual((result.status, result.frames, result.expanded), ("unknown", 0, 0))
        self.assertFalse(self.wire.sent)
