import asyncio
from contextlib import ExitStack
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from endpilot import FootGoal, NavigationPassage, NavigationRules, PlayerAbilities
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, vanilla_block_state_from_properties
from endpilot.entities import Entities
from endpilot.movement import Movement
from endpilot.protocol import write_batch
from test_placement import STONE, _PlacementHarness
from test_scheduled_input import ManualClock


LOWER, UPPER = (2, 100, 0), (2, 101, 0)
GOAL = FootGoal((4, 100, 0))
WOOD_CLOSED, WOOD_OPEN, WOOD_UPPER = 1832207010, 2660215111, 2887513581
RULES = NavigationRules(vertical_radius=0, open_passages=(LOWER,))


def gate(opened, facing):
    return vanilla_block_state_from_properties(
        "minecraft:fence_gate", {"open_bit": opened, "in_wall_bit": 0, "minecraft:cardinal_direction": facing},
        hashed=True,
    ).runtime_id


class NavigationPassageTests(_PlacementHarness):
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

    async def corridor(self, lower=WOOD_CLOSED, upper=WOOD_UPPER, *, second_row=False, held=0, west=True):
        terrain = []
        for cell in product(range(-1, 6), range(98, 104), range(-1, 3)):
            x, y, z = cell
            walkable = 0 <= x <= 4 and y in (100, 101) and z in (range(2) if second_row else (0,))
            block = HASHED_AIR_RUNTIME_ID if walkable else STONE
            if cell == LOWER:
                block = lower
            elif cell == UPPER:
                block = upper
            terrain.extend((self.block(cell, block), self.block(cell, layer=1)))
        pose = self.b.MovePlayerPacket(
            player_id=7, pos=self.b.Vec3(x=.5 if west else 4.5, y=101.62, z=.5), on_ground=True,
        )
        await self.deliver(*terrain, pose, self.slot(held), *(self.slot(0, slot=i) for i in range(1, 9)))
        self.wire.sent.clear()

    def clicks(self):
        return [packet.variant_transaction for packet in self.wire.sent if isinstance(packet, self.b.InventoryTransactionPacket)]

    def receipts(self, *lower_ids, lower=LOWER):
        originals = iter(lower_ids)
        send = self.packets.send

        async def record(packet, **kwargs):
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                runtime_id = next(originals, None)
                if runtime_id is not None:
                    await self.deliver(self.block(lower, runtime_id))

        return patch.object(self.packets, "send", record)

    async def pressure_corridor(self, *, reverse=False):
        await self.corridor(west=not reverse)
        plate = 1, 100, 0
        def state(signal):
            return vanilla_block_state_from_properties(
                "minecraft:spruce_pressure_plate", {"redstone_signal": signal}, hashed=True,
            ).runtime_id
        await self.deliver(self.block(plate, state(0)))
        return plate, state(0), state(1)

    async def test_pressure_passage_observes_opening_and_reset_without_click(self):
        await self.assert_forward_pressure_passage(8, "found")

    async def test_pressure_passage_crosses_a_known_runout_at_a_window_boundary(self):
        await self.assert_forward_pressure_passage(2, "partial")

    async def assert_forward_pressure_passage(self, radius, plan_status):
        plate, inactive, active = await self.pressure_corridor()
        rules = NavigationRules(search_radius=radius, vertical_radius=0, pressure_passages=((plate, LOWER),))
        self.assertEqual(self.bot.plan_navigation(GOAL).status, "unreachable")
        preview = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual(preview.status, plan_status)
        self.assertTrue(preview.passages)
        if plan_status == "partial":
            self.assertEqual(preview.endpoint, LOWER)
        send = self.packets.send
        events = []
        armed = released = False

        async def update(packet, **kwargs):
            nonlocal armed, released
            await send(packet, **kwargs)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            if not armed and 1.1 <= packet.pos.x <= 1.8:
                armed = True
                await self.deliver(self.block(plate, active), self.block(LOWER, WOOD_OPEN))
            if armed and not released and packet.pos.x > 3.4:
                released = True
                await self.deliver(self.block(plate, inactive), self.block(LOWER, WOOD_CLOSED))

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(GOAL, rules=rules, on_event=events.append, timeout=8)
        self.assertEqual(result.status, "reached", result)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "passed", "restored"])
        self.assertFalse(self.clicks())
        self.assertTrue(armed and released)
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passage_reverse_click_then_leaves_plate_to_reset(self):
        plate, inactive, active = await self.pressure_corridor(reverse=True)
        goal = FootGoal((0, 100, 0))
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER),))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        self.assertEqual(self.bot.plan_navigation(goal, rules=RULES).status, "unreachable")
        rules = replace(rules, open_passages=(LOWER,))
        send = self.packets.send
        events = []
        armed = released = False

        async def update(packet, **kwargs):
            nonlocal armed, released
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                if len(self.clicks()) == 1:
                    await self.deliver(self.block(LOWER, WOOD_OPEN))
            elif isinstance(packet, self.b.PlayerAuthInputPacket):
                if not armed and 1.1 <= packet.pos.x < 2:
                    armed = True
                    await self.deliver(self.block(plate, active))
                if armed and not released and packet.pos.x < .7:
                    released = True
                    await self.deliver(self.block(plate, inactive), self.block(LOWER, WOOD_CLOSED))

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(goal, rules=rules, on_event=events.append, timeout=8)
        self.assertEqual(result.status, "reached", result)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "passed", "restored"])
        self.assertEqual(len(self.clicks()), 1)
        self.assertTrue(armed and released)
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passage_retains_partial_result_when_plate_stays_pressed(self):
        plate, inactive, active = await self.pressure_corridor()
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER),))
        send = self.packets.send
        events = []
        armed = False

        async def update(packet, **kwargs):
            nonlocal armed
            await send(packet, **kwargs)
            if not armed and isinstance(packet, self.b.PlayerAuthInputPacket) and packet.pos.x > 1.1:
                armed = True
                await self.deliver(self.block(plate, active), self.block(LOWER, WOOD_OPEN))

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(FootGoal(plate), rules=rules, on_event=events.append, timeout=8)
        self.assertEqual((result.status, result.stand_position, result.reason),
                         ("unknown", plate, "passage_restore_unconfirmed"))
        self.assertNotIn("restored", [event.passage_phase for event in events])
        self.assertEqual(self.bot.observed_block_state(plate).runtime_id, active)
        self.assertFalse(self.clicks())
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passage_cancel_restores_safely_before_propagating(self):
        await self.assert_pressure_cancel_restoration(changed=False)

    async def test_pressure_passage_cancel_preserves_a_later_plate_change(self):
        await self.assert_pressure_cancel_restoration(changed=True)

    async def assert_pressure_cancel_restoration(self, *, changed):
        plate, inactive, active = await self.pressure_corridor(reverse=True)
        rules = replace(RULES, pressure_passages=((plate, LOWER),))
        events = []

        def cancel(event):
            events.append(event)
            if event.passage_phase == "opened":
                if changed:
                    updates = (self.block(plate, active), self.block(plate, inactive))
                    self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(p) for p in updates))
                asyncio.current_task().cancel()

        with self.receipts(WOOD_OPEN, WOOD_CLOSED), self.assertRaises(asyncio.CancelledError):
            await self.bot.navigate(FootGoal((0, 100, 0)), rules=rules, on_event=cancel, timeout=8)
        phases = [event.passage_phase for event in events if event.kind == "passage"]
        self.assertEqual(phases, ["opened", "external_change" if changed else "restored"])
        self.assertEqual(self.bot.observed_block_state(plate).runtime_id, inactive)
        self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_OPEN if changed else WOOD_CLOSED)
        self.assertEqual(len(self.clicks()), 1 if changed else 2)
        self.assertTrue(all(frame.pos.x > 3 for frame in self.wire.sent if isinstance(frame, self.b.PlayerAuthInputPacket)))
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passage_cancel_restores_after_first_plate_frame_is_corrected(self):
        plate, inactive, _ = await self.pressure_corridor(reverse=True)
        rules = replace(RULES, pressure_passages=((plate, LOWER),))
        b = self.b
        sent = self.packets.send
        events = []
        corrected = False

        async def correct_first_approach(packet, **kwargs):
            nonlocal corrected
            await sent(packet, **kwargs)
            if isinstance(packet, b.InventoryTransactionPacket):
                await self.deliver(self.block(LOWER, WOOD_OPEN if len(self.clicks()) == 1 else WOOD_CLOSED))
            elif (isinstance(packet, b.PlayerAuthInputPacket) and not corrected
                  and self.clicks() and packet.pos.x < 2.3):
                corrected = True
                await self.deliver(b.CorrectPlayerMovePredictionPacket(
                    pos=b.Vec3(x=3.505, y=101.62, z=.5), pos_delta=b.Vec3(x=0, y=0, z=0),
                    on_ground=True, tick=packet.client_tick,
                ))
                asyncio.current_task().cancel()

        with patch.object(self.packets, "send", correct_first_approach), self.assertRaises(asyncio.CancelledError):
            await self.bot.navigate(FootGoal((0, 100, 0)), rules=rules, on_event=events.append, timeout=8)
        self.assertTrue(corrected)
        self.assertEqual(len(self.clicks()), 2)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "restored"])
        self.assertAlmostEqual(self.movement.state.feet_position[0], 3.505, places=3)
        self.assertEqual(self.bot.observed_block_state(plate).runtime_id, inactive)
        self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_CLOSED)
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passages_require_a_dry_stopping_cell_between_doors(self):
        plate, inactive, _ = await self.pressure_corridor()
        pad2, door2, goal = (3, 100, 0), (4, 100, 0), FootGoal((5, 100, 0))
        await self.deliver(
            self.block(pad2, inactive), self.block(door2, WOOD_CLOSED), self.block((4, 101, 0), WOOD_UPPER),
            *(self.block((5, y, 0), HASHED_AIR_RUNTIME_ID, layer=layer)
              for y, layer in product((100, 101), (0, 1))),
        )
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER), (pad2, door2)))
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unreachable")
        route = await self.bot.navigate(goal, rules=rules, timeout=4)
        self.assertEqual((route.status, route.frames), ("unreachable", 0))
        self.assertTrue(all(frame.pos.x < .7 for frame in self.wire.sent
                            if isinstance(frame, self.b.PlayerAuthInputPacket)))
        self.assertFalse(self.clicks())
        self.assertEqual([self.bot.observed_block_state(cell).runtime_id for cell in (plate, LOWER, pad2, door2)],
                         [inactive, WOOD_CLOSED, inactive, WOOD_CLOSED])

    async def test_pressure_passage_records_an_actor_present_at_the_plate_update(self):
        plate, _, active = await self.pressure_corridor()
        b = self.b
        self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        self.movement._entities.start()
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER),))
        send = self.packets.send
        events = []
        injected = False

        async def update(packet, **kwargs):
            nonlocal injected
            await send(packet, **kwargs)
            if (not injected and isinstance(packet, b.PlayerAuthInputPacket) and packet.pos.x > .7):
                self.assertLess(self.movement.state.feet_position[0], .7)
                injected = True
                await self.deliver(
                    b.AddActorPacket(entity_id=41, runtime_id=42, actor_type="minecraft:armor_stand",
                                     pos=b.Vec3(x=1.5, y=100, z=.5)),
                    self.block(plate, active), self.block(LOWER, WOOD_OPEN), b.RemoveActorPacket(entity_id=41),
                )

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(GOAL, rules=rules, on_event=events.append, timeout=8)
        self.assertTrue(injected)
        self.assertEqual(result.status, "unknown", result)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"], ["external_change"])
        self.assertTrue(all(frame.pos.x < 1.7 for frame in self.wire.sent if isinstance(frame, b.PlayerAuthInputPacket)))
        self.assertFalse(self.clicks())

    def test_pressure_passages_require_one_plate_for_each_door(self):
        pair = (1, 100, 0), LOWER
        self.assertEqual(NavigationRules(pressure_passages=(pair, pair)).pressure_passages, (pair,))
        with self.assertRaisesRegex(ValueError, "one pressure plate per door"):
            NavigationRules(pressure_passages=(pair, ((3, 100, 0), LOWER)))

    async def test_pressure_passage_keeps_footprint_off_plate_for_an_unannounced_runout(self):
        await self.assert_pressure_seam(announced=False)

    async def test_pressure_passage_requests_announced_runout_before_touching_plate(self):
        await self.assert_pressure_seam(announced=True)

    async def assert_pressure_seam(self, *, announced):
        b = self.b
        plate, lower, upper = (14, 100, 5), (15, 100, 5), (15, 101, 5)
        inactive, active = (
            vanilla_block_state_from_properties("minecraft:spruce_pressure_plate", {"redstone_signal": signal},
                                                hashed=True).runtime_id for signal in (0, 1)
        )
        terrain = [b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        )]
        for cell in product(range(10, 16), range(98, 104), range(4, 7)):
            x, y, z = cell
            walkable = x >= 11 and y in (100, 101) and z == 5
            block = {plate: inactive, lower: WOOD_CLOSED, upper: WOOD_UPPER}.get(
                cell, HASHED_AIR_RUNTIME_ID if walkable else STONE,
            )
            terrain.extend((self.block(cell, block), self.block(cell, layer=1)))
        if announced:
            terrain.append(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=0,
                                              client_request_sub_chunk_limit=-1))
        await self.deliver(*terrain, b.MovePlayerPacket(
            player_id=7, pos=b.Vec3(x=12.5, y=101.62, z=5.5), on_ground=True,
        ))
        self.wire.sent.clear()
        send = self.packets.send
        requested = pressed = released = False

        async def update(packet, **kwargs):
            nonlocal requested, pressed, released
            await send(packet, **kwargs)
            if isinstance(packet, b.SubChunkRequestPacket):
                self.assertTrue(announced)
                self.assertFalse(requested)
                requested = True
                walls = [(x, y, z) for x, y, z in product(range(16, 19), (100, 101), range(4, 7))
                         if z != 5 or x == 18]
                await self.deliver(
                    b.SubChunkPacket(
                        dimension_type=0, center_pos=b.SubChunkPos(x=1, y=6, z=0),
                        sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                            sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                            result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                        )],
                    ),
                    *(self.block(cell, STONE) for cell in ((16, 99, 5), (17, 99, 5), *walls)),
                )
            elif isinstance(packet, b.PlayerAuthInputPacket):
                if packet.pos.x > 13.7:
                    self.assertTrue(requested)
                    self.assertIsNotNone(self.blocks.observed_block((16, 100, 5), layer=1))
                if not pressed and packet.pos.x > 14.1:
                    pressed = True
                    await self.deliver(self.block(plate, active), self.block(lower, WOOD_OPEN))
                if pressed and not released and packet.pos.x > 16.4:
                    released = True
                    await self.deliver(self.block(plate, inactive), self.block(lower, WOOD_CLOSED))

        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, lower),))
        goal = FootGoal((17, 100, 5))
        with patch.object(self.packets, "send", update), ExitStack() as scope:
            if announced:
                clock = ManualClock()
                loop = asyncio.get_running_loop()
                wall_time = loop.time
                start = wall_time()
                scope.enter_context(clock.patch_movement())
                # Real time still advances if a packet wait stalls the simulated input.
                scope.enter_context(patch.object(loop, "time", lambda: max(wall_time(), start + clock.now_ns / 1e9)))
            result = await self.bot.navigate(goal, rules=rules, timeout=5)
        self.assertFalse(self.clicks())
        frames = [packet for packet in self.wire.sent if isinstance(packet, b.PlayerAuthInputPacket)]
        self.assertEqual(requested and pressed and released, announced)
        if announced:
            self.assertEqual((result.status, result.stand_position), ("reached", goal.position), result)
            self.assertTrue(any(frame.raw_move_vector.x or frame.raw_move_vector.y for frame in frames))
            self.assertEqual((frames[-1].raw_move_vector.x, frames[-1].raw_move_vector.y), (0, 0))
        else:
            self.assertIn(result.status, ("unknown", "budget"), result)
            self.assertFalse(pressed)
            self.assertFalse(any(frame.raw_move_vector.x or frame.raw_move_vector.y for frame in frames))
        self.assertEqual(self.bot.observed_block_state(plate).runtime_id, inactive)
        self.assertEqual(self.bot.observed_block_state(lower).runtime_id, WOOD_CLOSED)

    async def test_pressure_passage_rejects_a_door_reclosed_before_entering(self):
        plate, inactive, active = await self.pressure_corridor()
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER),))
        send = self.packets.send
        events = []
        armed = False

        async def update(packet, **kwargs):
            nonlocal armed
            await send(packet, **kwargs)
            if not armed and isinstance(packet, self.b.PlayerAuthInputPacket) and packet.pos.x > 1.1:
                armed = True
                await self.deliver(self.block(plate, active), self.block(LOWER, WOOD_OPEN),
                                   self.block(LOWER, WOOD_CLOSED))

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(GOAL, rules=rules, on_event=events.append, timeout=8)
        self.assertEqual(result.status, "unknown", result)
        self.assertIn("external_change", [event.passage_phase for event in events])
        self.assertNotIn("restored", [event.passage_phase for event in events])
        self.assertTrue(all(packet.pos.x < 1.7 for packet in self.wire.sent
                            if isinstance(packet, self.b.PlayerAuthInputPacket)))
        self.assertFalse(self.clicks())
        self.assertFalse(self.blocks._passage_clicks)

    async def test_pressure_passage_preserves_the_initially_open_door(self):
        plate, inactive, active = await self.pressure_corridor()
        await self.deliver(self.block(LOWER, WOOD_OPEN))
        rules = NavigationRules(vertical_radius=0, pressure_passages=((plate, LOWER),))
        send = self.packets.send
        events = []
        armed = released = False

        async def update(packet, **kwargs):
            nonlocal armed, released
            await send(packet, **kwargs)
            if not isinstance(packet, self.b.PlayerAuthInputPacket):
                return
            if not armed and 1.1 <= packet.pos.x <= 1.8:
                armed = True
                await self.deliver(self.block(plate, active))
            if armed and not released and packet.pos.x > 3.4:
                released = True
                await self.deliver(self.block(plate, inactive))

        with patch.object(self.packets, "send", update):
            result = await self.bot.navigate(GOAL, rules=rules, on_event=events.append, timeout=8)
        self.assertEqual(result.status, "reached", result)
        self.assertTrue(armed and released)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"], ["passed"])
        self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_OPEN)
        self.assertFalse(self.clicks())

    async def test_one_authorized_door_is_opened_crossed_and_restored(self):
        await self.corridor()
        self.assertEqual(self.bot.plan_navigation(GOAL).status, "unreachable")
        self.assertEqual((await self.bot.navigate(GOAL)).status, "unreachable")
        self.assertFalse(self.wire.sent)
        plan = self.bot.plan_navigation(GOAL, rules=RULES)
        self.assertEqual(plan.passages, (NavigationPassage((1, 100, 0), LOWER, (WOOD_CLOSED, WOOD_UPPER)),))
        self.assertFalse(self.wire.sent)
        events = []
        with self.receipts(WOOD_OPEN, WOOD_CLOSED):
            result = await self.bot.navigate(GOAL, rules=RULES, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "passed", "restored"])
        clicks = self.clicks()
        self.assertEqual(len(clicks), 2)
        self.assertTrue(all(click.item.id == 0 and (click.pos.x, click.pos.y, click.pos.z) in (LOWER, UPPER)
                            for click in clicks))
        self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_CLOSED)
        self.assertEqual(self.bot.observed_block_state(UPPER).runtime_id, WOOD_UPPER)
        self.assertFalse(self.blocks._block_observers)

    async def test_neighbor_support_enters_the_route_before_a_partial_window_opens_the_door(self):
        await self.corridor()
        start = (-1, 100, 0)
        await self.deliver(
            *(self.block((-1, y, 0)) for y in (99, 100, 101)),
            self.b.MovePlayerPacket(player_id=7, pos=self.b.Vec3(x=-.1, y=101.62, z=.5), on_ground=True),
        )
        self.wire.sent.clear()
        rules = replace(RULES, search_radius=4)
        plan = self.bot.plan_navigation(GOAL, rules=rules)
        self.assertEqual((plan.status, plan.nodes[:2], plan.endpoint), ("partial", (start, (0, 100, 0)), (3, 100, 0)))
        self.assertEqual(plan.passages, (NavigationPassage((1, 100, 0), LOWER, (WOOD_CLOSED, WOOD_UPPER)),))

        events = []
        with self.receipts(WOOD_OPEN, WOOD_CLOSED):
            result = await self.bot.navigate(GOAL, rules=rules, on_event=events.append)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "passed", "restored"])
        self.assertEqual(len(self.clicks()), 2)
        first = self.wire.sent[0]
        self.assertIsInstance(first, self.b.PlayerAuthInputPacket)
        self.assertGreater(first.pos.x, -.1)
        self.assertAlmostEqual(first.pos.y, 101.62, places=4)
        frames = [packet for packet in self.wire.sent if isinstance(packet, self.b.PlayerAuthInputPacket)]
        self.assertEqual([list(frame.input_data) for frame in frames[-2:]], [[], []])

    async def test_announced_terrain_beyond_closed_door_is_requested_before_movement_or_click(self):
        await self.assert_chunk_door(14)

    async def test_closed_door_on_the_last_column_cell_requests_its_missing_neighbor(self):
        await self.assert_chunk_door(15)

    async def test_seam_door_without_permission_does_not_request_the_neighbor(self):
        await self.assert_chunk_door(15, allowed=False, expected="unreachable")

    async def test_seam_door_keeps_unannounced_neighbor_unknown(self):
        await self.assert_chunk_door(15, announced=False, expected="unknown")

    async def test_loaded_solid_wall_beyond_the_seam_door_prevents_the_click(self):
        await self.assert_chunk_door(15, blocked=True, expected="unreachable")

    async def test_loaded_solid_wall_beyond_the_inset_door_prevents_the_click(self):
        await self.assert_chunk_door(14, blocked=True, expected="unreachable")

    async def assert_chunk_door(self, door_x, *, allowed=True, announced=True, blocked=False, expected="reached"):
        b = self.b
        lower, upper = (door_x, 100, 5), (door_x, 101, 5)
        goal = FootGoal((17, 100, 5))
        rules = replace(RULES, open_passages=(lower,) if allowed else ())
        terrain = []
        for cell in product(range(10, 16), range(98, 104), range(4, 7)):
            x, y, z = cell
            block = HASHED_AIR_RUNTIME_ID if x >= 11 and y in (100, 101) and z == 5 else STONE
            if cell == lower:
                block = WOOD_CLOSED
            elif cell == upper:
                block = WOOD_UPPER
            terrain.extend((self.block(cell, block), self.block(cell, layer=1)))
        if announced:
            terrain.append(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=0,
                                              client_request_sub_chunk_limit=-1))
        await self.deliver(
            *terrain, *(self.slot(0, slot=i) for i in range(9)),
            b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=door_x - 1.5, y=101.62, z=5.5), on_ground=True),
        )
        self.wire.sent.clear()
        self.assertEqual(self.bot.plan_navigation(goal, rules=rules).status, "unknown" if allowed else "unreachable")
        self.assertFalse(self.wire.sent)
        with self.receipts(WOOD_OPEN, WOOD_CLOSED, lower=lower):
            send = self.packets.send

            async def reply(packet, **kwargs):
                await send(packet, **kwargs)
                if isinstance(packet, b.SubChunkRequestPacket):
                    self.assertEqual(len(self.wire.sent), 1)
                    offset, = packet.sub_chunk_pos_offsets
                    self.assertEqual((packet.center_pos.x + offset.x, packet.center_pos.y + offset.y,
                                      packet.center_pos.z + offset.z), (1, 6, 0))
                    walls = [(x, y, z) for x, y, z in product(range(16, 19), (100, 101), range(4, 7))
                             if z != 5 or x == 18 or (x == 16 and blocked)]
                    floors = [(x, 99, 5) for x in (16, 17)]
                    await self.deliver(
                        b.SubChunkPacket(
                            dimension_type=0, center_pos=b.SubChunkPos(x=1, y=6, z=0),
                            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=0, z=0),
                                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
                            )],
                        ),
                        *(self.block(cell, STONE) for cell in (*floors, *walls)),
                    )
                elif isinstance(packet, b.InventoryTransactionPacket):
                    self.assertEqual(self.blocks.column_coverage((1, 0)).received_section_ys, (6,))
                    self.assertIsNotNone(self.blocks.observed_block((16, 100, 5)))

            events = []
            with patch.object(self.packets, "send", reply):
                result = await self.bot.navigate(goal, rules=rules, on_event=events.append)

        requests = [packet for packet in self.wire.sent if isinstance(packet, b.SubChunkRequestPacket)]
        self.assertEqual(len(requests), int(allowed and announced))
        self.assertEqual(result.status, expected)
        if expected == "reached":
            self.assertEqual(result.stand_position, goal.position)
            self.assertEqual([event.plan.status for event in events if event.kind == "plan"],
                             ["unknown", "found", "found", "found"])
            self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                             ["opened", "passed", "restored"])
            self.assertEqual(len(self.clicks()), 2)
        else:
            self.assertEqual((result.frames, result.stand_position, self.clicks()), (0, None, []))
        self.assertEqual(self.bot.observed_block_state(lower).runtime_id, WOOD_CLOSED)

    async def test_floor_loss_during_open_receipt_wait_releases_the_action(self):
        await self.corridor()
        send = self.packets.send
        lost_at = None

        async def lose_floor(packet, **kwargs):
            nonlocal lost_at
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                lost_at = len(self.wire.sent)
                await self.deliver(self.block((1, 99, 0)))

        with patch.object(self.packets, "send", lose_floor):
            result = await asyncio.wait_for(self.bot.navigate(GOAL, rules=RULES, timeout=10), 4)
        self.assertEqual((result.status, result.reason, len(self.clicks())), ("unknown", "passage_open_unconfirmed", 1))
        self.assertEqual(len(self.wire.sent), lost_at)
        self.assertFalse(self.movement._action_lock.locked())
        await self.deliver(self.block(LOWER, WOOD_OPEN))

    async def test_ground_loss_interrupts_open_receipt_wait_with_no_input_budget_left(self):
        await self.corridor()
        b = self.b
        await self.deliver(b.MovePlayerPacket(player_id=7, pos=b.Vec3(x=1.5, y=101.62, z=.5), on_ground=True))
        self.wire.sent.clear()
        send = self.packets.send
        removed = None

        async def lose_floor(packet, **kwargs):
            nonlocal removed
            await send(packet, **kwargs)
            if isinstance(packet, b.PlayerAuthInputPacket) and self.clicks() and removed is None:
                async def remove_after_neutral_frame():
                    await asyncio.sleep(.1)
                    await self.deliver(self.block((1, 99, 0)))
                removed = asyncio.create_task(remove_after_neutral_frame())
                self.addAsyncCleanup(self.stop_task, removed)

        with patch.object(self.packets, "send", lose_floor):
            result = await asyncio.wait_for(self.bot.navigate(GOAL, rules=RULES, ticks=2, timeout=10), 2)
        self.assertEqual((result.status, result.reason, result.frames, len(self.clicks())),
                         ("unknown", "passage_open_unconfirmed", 0, 1))
        await removed
        self.assertEqual(len(self.wire.sent), 2)
        self.assertFalse(self.movement._action_lock.locked())
        await self.deliver(self.block(LOWER, WOOD_OPEN))

    async def test_losing_door_floor_while_moving_holds_pose_until_fresh_ground_correction(self):
        await self.corridor()
        send = self.packets.send
        lost_at = None

        async def lose_floor(packet, **kwargs):
            nonlocal lost_at
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket):
                await self.deliver(self.block(LOWER, WOOD_OPEN))
            elif (isinstance(packet, self.b.PlayerAuthInputPacket) and self.clicks() and lost_at is None
                  and (packet.move.x or packet.move.y)):
                lost_at = len(self.wire.sent)
                await self.deliver(self.block((2, 99, 0)))

        with patch.object(self.packets, "send", lose_floor):
            result = await asyncio.wait_for(self.bot.navigate(GOAL, rules=RULES, timeout=10), 4)
        self.assertEqual((result.status, result.stand_position, len(self.clicks())), ("unknown", None, 1))
        self.assertIsNotNone(lost_at)
        cleanup = self.wire.sent[lost_at:]
        self.assertTrue(cleanup)
        self.assertTrue(all(not (packet.move.x or packet.move.y or packet.pos_delta.x or packet.pos_delta.z)
                            for packet in cleanup))
        self.assertTrue(self.bot.movement_state.moving)
        retry = await self.bot.navigate(FootGoal((1, 100, 0)), rules=RULES)
        self.assertEqual((retry.status, retry.frames), ("unknown", 0))
        last = cleanup[-1]
        await self.deliver(self.b.CorrectPlayerMovePredictionPacket(
            pos=last.pos, pos_delta=self.b.Vec3(x=0, y=0, z=0), on_ground=True, tick=last.client_tick,
        ))
        self.assertFalse(self.bot.movement_state.moving)

    async def test_floor_loss_at_restore_submission_rejects_the_click(self):
        await self.corridor()
        attempts = 0
        send = self.packets.send

        async def lose_floor(packet, **kwargs):
            nonlocal attempts
            if isinstance(packet, self.b.InventoryTransactionPacket):
                attempts += 1
                if attempts == 2:
                    await self.deliver(self.block((3, 99, 0)))
            await send(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket) and attempts == 1:
                await self.deliver(self.block(LOWER, WOOD_OPEN))

        with patch.object(self.packets, "send", lose_floor):
            result = await asyncio.wait_for(self.bot.navigate(GOAL, rules=RULES, timeout=10), 5)
        self.assertEqual((result.status, result.stand_position, attempts, len(self.clicks())), ("unknown", None, 2, 1))
        self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_OPEN)
        self.assertFalse(self.movement._action_lock.locked())

    async def test_equal_route_without_a_click_takes_precedence(self):
        await self.corridor(second_row=True)
        goal = FootGoal((4, 100, 1))
        plan = self.bot.plan_navigation(goal, rules=RULES)
        self.assertEqual((plan.status, plan.cost, plan.passages), ("found", 5, ()))
        self.assertNotIn(LOWER, plan.nodes)
        result = await self.bot.navigate(goal, rules=RULES)
        self.assertEqual((result.status, result.stand_position, self.clicks()), ("reached", goal.position, []))

    async def test_incomplete_mismatched_or_wet_door_is_never_clicked(self):
        await self.corridor()
        for replacement in (self.block(UPPER), self.block(UPPER, 1568108985),
                            self.block(UPPER, 0x483B8B2A, layer=1)):
            with self.subTest(replacement=replacement):
                await self.deliver(self.block(UPPER, WOOD_UPPER), self.block(UPPER, layer=1), replacement)
                result = await self.bot.navigate(GOAL, rules=RULES)
                self.assertIn(result.status, ("unknown", "unreachable"))
                self.assertEqual(self.clicks(), [])

    async def test_gate_preserves_exact_state_or_reports_the_reversed_closed_state(self):
        east, west = gate(False, "east"), gate(False, "west")
        for side, opened, closed, expected in (("west", gate(True, "east"), east, "reached"),
                                               ("east", gate(True, "west"), west, "unknown")):
            with self.subTest(side=side):
                await self.corridor(east, HASHED_AIR_RUNTIME_ID, west=side == "west")
                goal = GOAL if side == "west" else FootGoal((0, 100, 0))
                events = []
                with self.receipts(opened, closed):
                    result = await self.bot.navigate(goal, rules=RULES, on_event=events.append)
                self.assertEqual((result.status, result.stand_position), (expected, goal.position))
                self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                                 ["opened", "passed", "restored" if expected == "reached" else "restore_unknown"])
                self.assertEqual(len(self.clicks()), 2)
                self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, closed)
                if expected == "unknown":
                    self.assertEqual(result.reason, "passage_closed_orientation_changed")

    async def test_rechecks_empty_hand_and_door_pair_at_the_send_boundary(self):
        for change in (self.slot(1), self.block(UPPER)):
            with self.subTest(change=change):
                await self.corridor()
                send = self.packets.send

                async def change_before_send(packet, **kwargs):
                    if isinstance(packet, self.b.InventoryTransactionPacket):
                        await self.deliver(change)
                    await send(packet, **kwargs)

                with patch.object(self.packets, "send", change_before_send):
                    result = await self.bot.navigate(GOAL, rules=RULES)
                self.assertEqual((result.status, self.clicks()), ("unknown", []))

    async def test_known_door_permission_denial_is_rejected_without_click(self):
        await self.corridor()
        self.bot._player_state = SimpleNamespace(
            abilities=PlayerAbilities(abilities_set=1 << int(self.b.AbilitiesIndex.DOORS_AND_SWITCHES)),
            close=lambda: None,
            aclose=AsyncMock(),
        )
        result = await self.bot.navigate(GOAL, rules=RULES)
        self.assertEqual((result.status, result.reason, self.clicks()), ("rejected", "passage_permission", []))

    async def test_door_is_not_restored_after_an_observed_external_round_trip(self):
        await self.corridor()
        events = []

        def observe(event):
            events.append(event)
            if event.passage_phase == "opened":
                packets = self.block(LOWER, WOOD_CLOSED), self.block(LOWER, WOOD_OPEN)
                self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in packets))

        with self.receipts(WOOD_OPEN):
            result = await self.bot.navigate(GOAL, rules=RULES, on_event=observe)
        self.assertEqual((result.status, result.reason, len(self.clicks())), ("unknown", "passage_external_change", 1))
        self.assertIn("external_change", [event.passage_phase for event in events])

    async def test_armor_stand_geometry_distinguishes_door_occupancy(self):
        b = self.b
        entities = self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        entities.start()
        for position, pose, collision_report, expected in (
            ((3.5, 100, 1.5), 0, None, "reached"),
            ((2.5, 100, .5), 0, None, "unknown"),
            ((3.5, 100, 1.5), 1, None, "unknown"),
            ((3.5, 100, 1.5), None, None, "unknown"),
            ((3.5, 100, 1.5), 0, "spawn", "unknown"),
            ((3.5, 100, 1.5), 0, "later", "unknown"),
        ):
            with self.subTest(position=position, pose=pose, collision_report=collision_report):
                await self.corridor()
                data = [(0, b.DataItemInt64Payload(value=0)), (92, b.DataItemInt64Payload(value=0)),
                        (38, b.DataItemFloatPayload(value=1)), (53, b.DataItemFloatPayload(value=.5)),
                        (54, b.DataItemFloatPayload(value=1.975))]
                if pose is not None:
                    data.append((int(b.ActorDataIDs.POSE_INDEX), b.DataItemIntPayload(value=pose)))
                collision = b.DataItemEntry(id=int(b.ActorDataIDs.COLLISION_BOX),
                                            payload=b.DataItemVec3Payload(value=b.Vec3(x=2, y=3, z=2)))
                entries = [b.DataItemEntry(id=key, payload=value) for key, value in data]
                if collision_report == "spawn":
                    entries.append(collision)
                await self.deliver(b.AddActorPacket(
                    entity_id=41, runtime_id=42, actor_type="minecraft:armor_stand", pos=b.Vec3(
                        x=position[0], y=position[1], z=position[2]),
                    data=b.SynchedActorData.CopyableDataList(data=entries),
                ))
                if collision_report == "later":
                    self.assertIsNotNone(self.bot.observed_entity_geometry(42).bounding_box)
                    await self.deliver(b.SetActorDataPacket(
                        id=42, packed_items=b.SynchedActorData.CopyableDataList(data=[collision]),
                    ))
                if collision_report is not None:
                    geometry = self.bot.observed_entity_geometry(42)
                    self.assertEqual((geometry.reported_width, geometry.reported_height), (.5, 1.975000023841858))
                with self.receipts(WOOD_OPEN, WOOD_CLOSED):
                    result = await self.bot.navigate(GOAL, rules=RULES)
                self.assertEqual((result.status, len(self.clicks())), (expected, 2 if expected == "reached" else 0))
                self.assertEqual(self.bot.observed_block_state(LOWER).runtime_id, WOOD_CLOSED)
                await self.deliver(b.RemoveActorPacket(entity_id=41))

    async def test_actor_in_the_doorway_prevents_the_restore_click(self):
        await self.corridor()
        entities = self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        entities.start()

        def observe(event):
            if event.passage_phase == "passed":
                actor = self.b.AddActorPacket(entity_id=41, runtime_id=42, actor_type="minecraft:villager_v2",
                                              pos=self.b.Vec3(x=2.5, y=100, z=.5))
                self.wire.incoming.put_nowait(write_batch([self.bot.protocol.encode(actor)]))

        with self.receipts(WOOD_OPEN):
            result = await self.bot.navigate(GOAL, rules=RULES, on_event=observe)
        self.assertEqual((result.status, result.stand_position, result.reason),
                         ("unknown", GOAL.position, "passage_restore_unconfirmed"))
        self.assertEqual(len(self.clicks()), 1)

    async def test_cancellation_keeps_open_observation_and_sends_no_compensation(self):
        await self.corridor()
        events = []
        at_open = None

        def cancel(event):
            nonlocal at_open
            events.append(event)
            if event.passage_phase == "opened":
                at_open = len(self.wire.sent)
                asyncio.current_task().cancel()

        with self.receipts(WOOD_OPEN), self.assertRaises(asyncio.CancelledError):
            await self.bot.navigate(GOAL, rules=RULES, on_event=cancel)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "restore_unknown"])
        self.assertEqual((events[-1].reason, len(self.clicks())), ("cancelled", 1))
        self.assertIsNotNone(at_open)
        self.assertTrue(all(not packet.move.x and not packet.move.y for packet in self.wire.sent[at_open:]
                            if isinstance(packet, self.b.PlayerAuthInputPacket)))
        self.assertFalse(self.movement.state.moving)
        self.assertFalse(self.movement._action_lock.locked())

    async def test_stop_returns_stopped_without_waiting_for_an_unconfirmed_open(self):
        await self.corridor()
        events = []
        sent = asyncio.Event()
        self.addCleanup(self.packets.subscribe_sent(lambda packet_id: sent.set()
                        if packet_id == self.b.InventoryTransactionPacket.ID else None))
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES, on_event=events.append))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(sent.wait(), 3)
        await asyncio.wait_for(self.bot.stop_moving(), 1)
        result = await task
        self.assertEqual((result.status, result.reason, len(self.clicks())), ("stopped", "passage_open_unconfirmed", 1))
        self.assertIn("open_unknown", [event.passage_phase for event in events])

    async def test_manual_click_respects_the_active_passage_but_other_cells_still_submit(self):
        await self.corridor()
        sent = asyncio.Event()
        self.addCleanup(self.packets.subscribe_sent(lambda packet_id: sent.set()
                        if packet_id == self.b.InventoryTransactionPacket.ID else None))
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(sent.wait(), 3)
        with self.assertRaisesRegex(RuntimeError, "passage.*unresolved click"):
            await self.bot.use_item_on(UPPER)
        other = (1, 99, 0)
        await self.bot.use_item_on(other)
        self.assertEqual([(click.pos.x, click.pos.y, click.pos.z) for click in self.clicks()][1:], [other])
        await self.deliver(self.block(LOWER, WOOD_OPEN))
        await self.bot.stop_moving()
        await task

    async def test_navigation_does_not_claim_a_manual_click_still_awaiting_observation(self):
        await self.corridor()
        await self.bot.use_item_on(UPPER)
        result = await self.bot.navigate(GOAL, rules=RULES, timeout=3)
        self.assertEqual((result.status, result.reason, len(self.clicks())), ("unknown", "passage_click_pending", 1))
        await self.deliver(self.block(LOWER, WOOD_OPEN))
        result = await self.bot.navigate(GOAL, rules=RULES)
        self.assertEqual((result.status, result.stand_position, len(self.clicks())), ("reached", GOAL.position, 1))

    async def test_open_container_respects_both_halves_of_a_navigation_click(self):
        await self.corridor()
        sent = asyncio.Event()
        cleanup = self.packets.subscribe_sent(lambda packet_id: sent.set()
                                              if packet_id == self.b.InventoryTransactionPacket.ID else None)
        self.addCleanup(cleanup)
        task = asyncio.create_task(self.bot.navigate(GOAL, rules=RULES))
        self.addAsyncCleanup(self.stop_task, task)
        await asyncio.wait_for(sent.wait(), 3)
        for half in (LOWER, UPPER):
            with self.subTest(half=half), self.assertRaisesRegex(RuntimeError, "passage.*unresolved click"):
                await self.bot.open_container(half, timeout=.2)
        self.assertEqual(len(self.clicks()), 1)

        other = (1, 99, 0)
        opening = await self.arm_click(self.bot.open_container(other))
        await self.deliver(self.b.ContainerOpenPacket(
            container_id=5, type=self.b.ContainerType.CONTAINER,
            pos=self.b.BlockPos(x=other[0], y=other[1], z=other[2]), entity_unique_id=-1,
        ))
        self.assertEqual((await opening).position, other)
        self.assertEqual([(click.pos.x, click.pos.y, click.pos.z) for click in self.clicks()][1:], [other])
        await self.bot.stop_moving()
        self.assertEqual((await task).status, "stopped")

    async def test_navigation_does_not_restore_a_door_opened_by_open_container(self):
        await self.corridor()
        opening = await self.arm_click(self.bot.open_container(UPPER))
        result = await self.bot.navigate(GOAL, rules=RULES)
        self.assertEqual((result.status, result.reason, len(self.clicks())), ("unknown", "passage_click_pending", 1))

        await self.deliver(self.block(LOWER, WOOD_OPEN))
        events = []
        result = await self.bot.navigate(GOAL, rules=RULES, on_event=events.append)
        self.assertEqual((result.status, result.stand_position, len(self.clicks())), ("reached", GOAL.position, 1))
        self.assertFalse(any(event.kind == "passage" for event in events))
        self.assertFalse(opening.done())

    async def test_unconfirmed_restore_allows_arrival_at_the_original_goal(self):
        await self.corridor()
        events = []
        with self.receipts(WOOD_OPEN):
            result = await self.bot.navigate(GOAL, rules=RULES, timeout=4.5, on_event=events.append)
        self.assertEqual((result.status, result.reason, result.stand_position),
                         ("unknown", "passage_restore_unconfirmed", GOAL.position))
        self.assertEqual(len(self.clicks()), 2)
        self.assertEqual([event.passage_phase for event in events if event.kind == "passage"],
                         ["opened", "passed", "restore_unknown"])

    async def test_restore_observation_can_arrive_while_walking_to_the_original_goal(self):
        await self.corridor()
        exited = False
        original = self.packets.send

        async def receive_during_walk(packet, **kwargs):
            nonlocal exited
            await original(packet, **kwargs)
            if isinstance(packet, self.b.InventoryTransactionPacket) and len(self.clicks()) == 1:
                await self.deliver(self.block(LOWER, WOOD_OPEN))
            if (isinstance(packet, self.b.PlayerAuthInputPacket) and len(self.clicks()) == 2
                    and not exited and packet.pos.x > 4.05):
                exited = True
                await self.deliver(self.block(LOWER, WOOD_CLOSED))

        with patch.object(self.packets, "send", receive_during_walk):
            result = await self.bot.navigate(GOAL, rules=RULES, timeout=4.5)
        self.assertTrue(exited)
        self.assertEqual((result.status, result.stand_position, len(self.clicks())), ("reached", GOAL.position, 2))

    async def test_door_receipts_follow_neutral_input_after_the_click(self):
        await self.corridor()
        original = self.packets.send
        pending = None
        receipts = []
        b = self.b

        async def receive_after_input(packet, **kwargs):
            nonlocal pending
            await original(packet, **kwargs)
            if isinstance(packet, b.InventoryTransactionPacket):
                self.assertIsNone(pending)
                pending = WOOD_OPEN if not receipts else WOOD_CLOSED
            if isinstance(packet, b.PlayerAuthInputPacket) and pending is not None:
                self.assertEqual((packet.move.x, packet.move.y), (0, 0))
                lower = b.UpdateSubChunkNetworkBlockInfo(pos=b.BlockPos(x=2, y=100, z=0), runtime_id=pending)
                upper = b.UpdateSubChunkNetworkBlockInfo(pos=b.BlockPos(x=2, y=101, z=0), runtime_id=WOOD_UPPER)
                receipts.append(pending)
                pending = None
                await self.deliver(b.UpdateSubChunkBlocksPacket(
                    sub_chunk_block_position=b.BlockPos(x=0, y=96, z=0),
                    blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=[lower, upper]),
                ))

        with patch.object(self.packets, "send", receive_after_input):
            result = await self.bot.navigate(GOAL, rules=RULES, timeout=4.5)
        self.assertEqual((result.status, result.stand_position), ("reached", GOAL.position))
        self.assertEqual(receipts, [WOOD_OPEN, WOOD_CLOSED])
        self.assertEqual(len(self.clicks()), 2)
