"""The selected Bot can place once without treating a silent route as arrival."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import test_navigation_dry_contract as dry
from endpilot._navigation_motion import DryFrame
from endpilot._navigation_predicted_place import LevelPlacementOrigin
from endpilot._navigation_terrain import standing_box
from endpilot.block_data import _lookup_state_ids
from endpilot.blocks import HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID
from endpilot.client_clock import TICK_PERIOD_NS
from endpilot.protocol import RawPacket


class PredictedPlacementContracts(IsolatedAsyncioTestCase):
    support = (3, 83, 5)
    target = (3, 84, 5)
    stone = _lookup_state_ids("minecraft:stone", {})[1]

    async def joined(self):
        self.bot, self.wire, self.plan, self.response, self.goal = (
            await dry.OwnedDrySessionContracts.make_bot(self, place_registry=True)
        )
        self.p = self.bot.protocol
        self.b = self.p.binding
        self.driver = self.bot._owned_dry_session
        self.clock = dry._VirtualInputClock()
        self.reader = self.bot.packets._reader_task
        self.owner = self.bot.packets._input_owner
        self.times = {}
        self.effect = None
        for owner, key, value in (
                (self.bot._session, "clock", self.clock),
                ("endpilot._navigation_owned_session", "perf_counter_ns", self.clock.now),
                ("endpilot._navigation_owned_session", "sleep", self.clock.sleep)):
            mocked = patch(owner + "." + key, value) if isinstance(owner, str) else patch.object(owner, key, value)
            mocked.start()
            self.addCleanup(mocked.stop)

        async def on_send(packet):
            kind = type(packet)
            if kind is self.b.SubChunkRequestPacket:
                self.wire.emit(self.response)
            if kind is self.b.PlayerAuthInputPacket:
                self.times[packet.client_tick] = self.clock.now()
            if self.effect is not None:
                await self.effect(packet)

        self.wire.on_send = on_send
        await self.applied(self.b.InventorySlotPacket.ID,
                           self.b.SetPlayerGameTypePacket(player_game_type=self.b.GameType.SURVIVAL), self.slot(2))

    def slot(self, count):
        return self.b.InventorySlotPacket(
            inventory_id=self.b.ContainerID.INVENTORY, slot=0,
            item=self.b.SerializedNetworkItemStackDescriptor(id=1, stack_size=count, net_id_variant=53),
        )

    def world(self, cell=None):
        x, y, z = self.target if cell is None else cell
        return self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=x, y=y, z=z), runtime_id=self.stone)

    async def applied(self, kind, *packets):
        waited = asyncio.create_task(self.bot.packets.wait_for_packet(kind, timeout=1))
        await asyncio.sleep(0)
        self.wire.emit(*packets)
        await waited

    async def navigate(self):
        result = await self.bot.navigate(self.goal, timeout=2)
        self.assertEqual((result.frames, result.reason, result.stand_position), (24, "effect_unobserved", None))
        self.final_tick = result.frames
        self.assertIsNotNone(self.driver._prediction)
        return result

    async def place(self, support=None, **options):
        return await self.bot.place_block(
            self.support if support is None else support, face=1,
            expected_block_name="minecraft:stone", **{"timeout": .23, **options},
        )

    def sends(self, kind):
        return [packet for packet in self.wire.sent if type(packet) is kind]

    async def denied(self):
        b = self.b
        for packet in (b.InventoryTransactionPacket(), self.p.encode(b.InventoryTransactionPacket()),
                       b.InteractPacket(), b.PlayerActionPacket(), b.MovePlayerPacket(),
                       self.plan.query.packet(self.p)):
            with self.assertRaises(PermissionError):
                await self.bot.packets.send(packet, _before_send=lambda: self.fail("not authorized to mark send"))

    async def test_single_click_then_neutral_and_both_original_receipts(self):
        await self.joined()
        await self.denied()
        await self.navigate()
        await self.denied()
        original = self.bot.position_observation
        prior_input = self.bot._movement.input_position
        prior_ground = self.bot._movement._server_grounding

        async def effect(packet):
            if type(packet) is self.b.InventoryTransactionPacket:
                await self.denied()
                with self.assertRaises(PermissionError):
                    await self.bot.packets.send(
                        self.driver._placement.packet, _before_send=lambda: self.fail("duplicate marked sent"))
                with self.assertRaises(PermissionError):
                    await self.bot.packets.send(self.b.ItemStackRequestPacket(),
                                                _before_send=lambda: self.fail("inventory marked sent"))
            if type(packet) is self.b.PlayerAuthInputPacket and packet.client_tick == self.final_tick + 1:
                self.wire.emit(self.world(), self.slot(1))

        self.effect = effect
        result = await self.place()
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        self.assertEqual(result.world_change.after.position, self.target)
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
        b = self.b
        (click,) = self.sends(b.InventoryTransactionPacket)
        inputs = self.sends(b.PlayerAuthInputPacket)
        terminal, neutral = inputs[-2:]
        pose = lambda vector: (vector.x, vector.y, vector.z)
        self.assertEqual((click.variant_transaction.slot, click.variant_transaction.item.stack_size), (0, 2))
        self.assertEqual(pose(click.variant_transaction.from_pos), pose(terminal.pos))
        self.assertEqual(pose(neutral.pos), pose(terminal.pos))
        self.assertEqual(pose(neutral.pos_delta), (0, 0, 0))
        look = self.bot._movement._rotation_towards(
            (self.support[0] + .5, self.target[1], self.support[2] + .5), pose(terminal.pos))
        self.assertGreater(look[0], 0)
        self.assertAlmostEqual(neutral.rot.x, look[0], places=4)
        self.assertAlmostEqual(neutral.rot.y, look[1], places=4)
        self.assertEqual((neutral.rot.x, neutral.rot.y), (neutral.interact_rotation.x, neutral.interact_rotation.y))
        self.assertFalse(neutral.input_data)
        self.assertEqual(self.wire.sent_raw[-2].packet_id, 30)
        self.assertEqual(self.wire.sent_raw[-1].packet_id, 144)
        self.assertEqual([packet.client_tick for packet in inputs], list(range(1, self.final_tick + 2)))
        self.assertGreaterEqual(self.times[neutral.client_tick] - self.times[terminal.client_tick], TICK_PERIOD_NS)
        self.assertIs(self.bot.position_observation, original)
        self.assertIsNone(self.bot.position)
        self.assertEqual(self.bot._movement.input_position, prior_input)
        self.assertIs(self.bot._movement._server_grounding, prior_ground)
        self.assertFalse(self.driver.allows_ordinary_input())
        await self.denied()
        with self.assertRaises(PermissionError):
            await self.bot.use_item_on(self.support)
        self.assertIs(self.bot.packets._reader_task, self.reader)
        self.assertIs(self.bot.packets._input_owner, self.owner)
        self.assertEqual(len(self.sends(b.InventoryTransactionPacket)), 1)

    async def test_post_neutral_original_same_values_preserve_dual_receipts_only(self):
        await self.joined()
        await self.navigate()
        b = self.b

        async def effect(packet):
            if type(packet) is b.PlayerAuthInputPacket and packet.client_tick == self.final_tick + 1:
                # A copied packet outside original dispatch is not a new
                # dependency observation even if its header/body decode.
                changed = b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=83, z=5), runtime_id=dry._AIR)
                self.driver._observe_resume(self.p.encode(changed))
                asyncio.get_running_loop().call_soon(
                    self.wire.emit, self.slot(1), self.world(self.support), self.world(),
                    self.world((10, 84, 10)), self.world(self.support), self.slot(1),
                )

        self.effect = effect
        result = await self.place()
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
        self.assertEqual(result.world_change.after.position, self.target)
        self.assertEqual(len(self.sends(b.InventoryTransactionPacket)), 1)
        self.assertEqual(len(self.sends(b.PlayerAuthInputPacket)), self.final_tick + 1)
        late = self.world(self.support)
        await self.applied(late.ID, late)
        self.assertIsNone(self.bot.position_observation)
        self.assertFalse(self.driver.allows_ordinary_input())
        await self.denied()

    async def test_post_neutral_rows_that_only_look_unchanged_do_not_complete(self):
        for scenario in ("different", "secondary", "aggregate_same", "aggregate_mixed", "subclient",
                         "in_flight",
                         "unknown_palette_row", "changed_secondary_cache", "target_changed_back"):
            with self.subTest(scenario=scenario):
                await self.joined()
                unknown = (3, 80, 3)  # optional registered row, not a proved route/interaction dependency
                if scenario == "unknown_palette_row":
                    self.response = dry.dry_reply(self.p, self.plan, material=(unknown, HASHED_UNKNOWN_RUNTIME_ID))
                await self.navigate()
                b = self.b
                support = b.BlockPos(x=self.support[0], y=self.support[1], z=self.support[2])
                target = b.BlockPos(x=self.target[0], y=self.target[1], z=self.target[2])
                same = self.world(self.support)
                alternate = _lookup_state_ids("minecraft:cobblestone", {})[1]
                standard_changes = [b.UpdateSubChunkNetworkBlockInfo(pos=support, runtime_id=self.stone)]
                if scenario == "aggregate_mixed":
                    standard_changes.append(b.UpdateSubChunkNetworkBlockInfo(
                        pos=b.BlockPos(x=3, y=83, z=6), runtime_id=alternate))
                aggregate = b.UpdateSubChunkBlocksPacket(
                    sub_chunk_block_position=b.BlockPos(x=0, y=80, z=0),
                    blocks_changed=b.UpdateSubChunkBlocksChangedInfo(standards=standard_changes),
                )
                fault = {
                    "different": b.UpdateBlockPacket(pos=support, runtime_id=alternate),
                    "secondary": b.UpdateBlockPacket(pos=support, layer=1, runtime_id=HASHED_AIR_RUNTIME_ID),
                    "aggregate_same": aggregate,
                    "aggregate_mixed": aggregate,
                    "subclient": RawPacket(same.ID | (1 << 10), self.p.encode(same).body),
                    "in_flight": same,
                    "unknown_palette_row": b.UpdateBlockPacket(
                        pos=b.BlockPos(x=unknown[0], y=unknown[1], z=unknown[2]),
                        runtime_id=HASHED_UNKNOWN_RUNTIME_ID),
                    "changed_secondary_cache": same,
                    "target_changed_back": b.UpdateBlockPacket(pos=target, runtime_id=dry._AIR),
                }[scenario]
                sequence = [self.slot(1), self.world(), fault, self.slot(1)]
                if scenario == "unknown_palette_row":
                    self.assertEqual(self.driver._prediction.rows[unknown], (HASHED_UNKNOWN_RUNTIME_ID, None))
                actual = [r if isinstance(r, RawPacket) else self.p.encode(r) for r in sequence]

                async def effect(packet):
                    if type(packet) is not b.PlayerAuthInputPacket or packet.client_tick != self.final_tick + 1:
                        return
                    if scenario == "changed_secondary_cache":
                        # A known absent layer differs from explicit air in
                        # the applied snapshot, even if both appear unoccupied.
                        self.bot._blocks._updates[(*self.support, 1)] = HASHED_AIR_RUNTIME_ID
                    if scenario == "in_flight":
                        assert not self.driver._placement.neutral_definite
                        await self.applied(b.InventorySlotPacket.ID, *sequence)
                    else:
                        asyncio.get_running_loop().call_soon(self.wire.emit_raw, *actual)

                self.effect = effect
                result = await self.place()
                self.assertEqual((result.submitted, result.reason), (True, "precondition_failed"))
                self.assertEqual((result.inventory_change.before.count, result.inventory_change.after.count), (2, 1))
                self.assertEqual(result.world_change.after.position, self.target)
                await self.denied()
                self.assertFalse(self.driver.allows_ordinary_input())
                self.assertEqual(len(self.sends(b.InventoryTransactionPacket)), 1)
                self.assertEqual(len(self.sends(b.PlayerAuthInputPacket)), self.final_tick + 1)

    async def test_in_flight_dual_receipts_wait_for_definite_click(self):
        await self.joined()
        await self.navigate()
        both = asyncio.Event()
        release = asyncio.Event()

        async def effect(packet):
            if type(packet) is self.b.InventoryTransactionPacket:
                await self.applied(self.b.InventorySlotPacket.ID, self.world(), self.slot(1))
                both.set()
                await release.wait()

        self.effect = effect
        placing = asyncio.create_task(self.place(timeout=.6))
        self.addAsyncCleanup(dry.OwnedDrySessionContracts.cancel_task, self, placing)
        await asyncio.wait_for(both.wait(), .5)
        self.assertFalse(placing.done())
        await self.denied()
        competing = asyncio.create_task(self.place((3, 83, 4), timeout=.6))
        self.addAsyncCleanup(dry.OwnedDrySessionContracts.cancel_task, self, competing)
        await asyncio.sleep(0)
        self.assertFalse(competing.done())
        release.set()
        result = await placing
        lost = await competing
        self.assertEqual((lost.submitted, lost.reason), (False, "precondition_failed"))
        self.assertEqual(len(self.sends(self.b.InventoryTransactionPacket)), 1)
        self.assertEqual((result.submitted, result.reason), (True, "observations_complete"))
        self.assertEqual(len(self.sends(self.b.PlayerAuthInputPacket)), self.final_tick)

    async def test_one_receipt_unknown_no_repeat(self):
        await self.joined()
        await self.navigate()

        async def effect(packet):
            if type(packet) is self.b.PlayerAuthInputPacket:
                self.wire.emit(self.world())

        self.effect = effect
        result = await self.place()
        self.assertEqual((result.submitted, result.reason), (True, "timed_out"))
        self.assertIsNotNone(result.world_change)
        self.assertIsNone(result.inventory_change)
        self.assertEqual(len(self.sends(self.b.PlayerAuthInputPacket)), self.final_tick + 1)
        await self.denied()
        self.assertEqual(len(self.sends(self.b.InventoryTransactionPacket)), 1)

    async def test_unknown_entered_click_and_cancel_do_not_advance(self):
        for mode in ("error", "cancel", "neutral_error"):
            with self.subTest(mode=mode):
                await self.joined()
                await self.navigate()
                entered = asyncio.Event()
                b = self.b

                async def effect(packet):
                    if (mode != "neutral_error" and type(packet) is b.InventoryTransactionPacket
                            or mode == "neutral_error" and type(packet) is b.PlayerAuthInputPacket):
                        entered.set()
                        if mode == "cancel":
                            await asyncio.Event().wait()
                        raise OSError("transport status unknown")

                self.effect = effect
                pending = asyncio.create_task(self.place())
                self.addAsyncCleanup(dry.OwnedDrySessionContracts.cancel_task, self, pending)
                await asyncio.wait_for(entered.wait(), .5)
                if mode == "cancel":
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError) as e:
                        await pending
                    result = e.exception.placement_progress
                else:
                    result = await pending
                self.assertEqual(result.reason, "cancelled" if mode == "cancel" else "send_failed")
                self.assertIs(result.submitted, True if mode == "neutral_error" else None)
                self.assertIsNone(result.world_change)
                self.assertIsNone(result.inventory_change)
                self.assertEqual(len(self.sends(b.PlayerAuthInputPacket)), self.final_tick + (mode == "neutral_error"))
                await self.denied()
                self.assertEqual(len(self.sends(b.InventoryTransactionPacket)), 1)

    async def test_correction_dirtied_floor_and_new_life_stop_followup(self):
        for scenario in ("correction", "wrong_tick", "dirty", "duplicate", "respawn"):
            with self.subTest(scenario=scenario):
                await self.joined()
                await self.navigate()
                b = self.b
                last = self.sends(b.PlayerAuthInputPacket)[-1]
                correction = b.CorrectPlayerMovePredictionPacket(pos=last.pos, tick=last.client_tick-1)
                wrong_tick = b.MovePlayerPacket(player_id=17, pos=last.pos, rot=last.rot,
                                                 on_ground=True, tick=last.client_tick - 1)
                respawn = b.RespawnPacket(runtime_id=17, state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN)
                fault = {"correction": correction, "wrong_tick": wrong_tick, "dirty": self.world((3, 83, 6)),
                         "duplicate": self.response, "respawn": respawn}[scenario]

                async def effect(packet):
                    if type(packet) is b.InventoryTransactionPacket:
                        await self.applied(fault.ID, fault)

                self.effect = effect
                result = await self.place()
                self.assertEqual((result.submitted, result.reason), (True, "precondition_failed"))
                self.assertEqual(len(self.sends(b.PlayerAuthInputPacket)), self.final_tick)
                await self.denied()

    async def test_geometry_and_stale_continuity_refuse_before_click(self):
        for fault in ("body", "clock"):
            with self.subTest(fault=fault):
                await self.joined()
                await self.navigate()
                if fault == "clock":
                    self.clock.advance(7 * TICK_PERIOD_NS)
                result = await self.place((3, 83, 6) if fault == "body" else self.support)
                self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
                self.assertFalse(self.sends(self.b.InventoryTransactionPacket))

    async def test_early_dirty_owner_and_wrong_expected_item_cannot_click(self):
        for scenario in ("floor", "wrong_item"):
            with self.subTest(scenario=scenario):
                await self.joined()
                await self.navigate()
                if scenario == "floor":
                    changed = self.world((3, 83, 6))
                    await self.applied(changed.ID, changed)
                    with self.assertRaises(PermissionError):
                        await self.place()
                else:
                    result = await self.bot.place_block(self.support, face=1,
                                                        expected_block_name="minecraft:cobblestone", timeout=.2)
                    self.assertEqual((result.submitted, result.reason), (False, "precondition_failed"))
                await self.denied()
                self.assertFalse(self.sends(self.b.InventoryTransactionPacket))
                self.assertEqual(len(self.sends(self.b.PlayerAuthInputPacket)), self.final_tick)

    def test_two_floors_and_full_ray_box_are_required(self):
        # One body straddles z=2, and one clear ray reaches a nearby inert
        # support. Unknown/unsafe rows on either side cannot be ignored.
        roles = standing_box((0, 84, 0), (3, 84, 4))
        rows = {pos: (self.stone if pos[1] == 83 else dry._AIR, None) for pos in roles.owners}
        terminal = DryFrame((0., 0.), (1.5, 85.62, 1.99), (0., 0., 0.), 0.)
        support = (3, 83, 2)
        self.assertEqual(LevelPlacementOrigin(terminal, 84, rows).against(support), self.stone)
        for bad, block in (((1, 83, 2), dry._AIR), ((1, 83, 1), dry._AIR),
                           ((2, 85, 1), self.stone), ((2, 85, 2), self.stone)):
            with self.subTest(bad=bad):
                self.assertIsNone(LevelPlacementOrigin(terminal, 84, {**rows, bad: (block, None)}).against(support))
