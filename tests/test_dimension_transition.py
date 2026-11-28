import asyncio
from dataclasses import FrozenInstanceError
import unittest
from unittest.mock import patch

from endpilot import Bot, DimensionTransition
from endpilot.protocol import RawPacket, write_batch
from endpilot.qa import PacketTimeline
from test_scheduled_input import ManualClock, Wire


class DimensionTransitionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("DimensionTraveler")
        self.b = self.bot.protocol.binding
        self.clock = ManualClock()
        self.enterContext(self.clock.patch_scheduler())
        self.addAsyncCleanup(self.bot.close)

    async def join(self, *early, timeline=None, dimension=0, runtime_id=7, transport="nethernet"):
        b = self.b
        self.wire = Wire(self.bot.protocol)
        self.wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.push(b.StartGamePacket(runtime_id=runtime_id, entity_id=4, block_network_ids_are_hashes=True,
                                   settings=b.LevelSettings(spawn_settings=b.SpawnSettings(dimension=dimension))),
                  *early, b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        with patch(f"endpilot.transport.{transport}.connect", return_value=self.wire):
            if transport == "raknet":
                await self.bot.join_raknet("127.0.0.1", timeline=timeline)
            else:
                await self.bot.join_nethernet("http://127.0.0.1:19132", timeline=timeline)

    def push(self, *packets):
        self.wire.incoming.put_nowait(write_batch(self.bot.protocol.encode(packet) for packet in packets))

    def change(self, dimension, screen_id, *, y=70, respawn=False):
        return self.b.ChangeDimensionPacket(dimension_id=dimension, pos=self.b.Vec3(x=10, y=y, z=8),
                                            loading_screen_id=screen_id, respawn=respawn)

    def credits(self, player_id=7, *, finished=False):
        state = self.b.ShowCreditsPacket.CreditsState
        return self.b.ShowCreditsPacket(player_id=player_id, credits_state=state.FINISHED if finished else state.START)

    def ack(self, runtime_id=7):
        return self.b.PlayerActionPacket(runtime_id=runtime_id, action=self.b.PlayerActionType.CHANGE_DIMENSION_ACK,
                                         pos=self.b.BlockPos(), result_pos=self.b.BlockPos(), face=0)

    def moved(self, x, *, reset_position=1):
        return self.b.MovePlayerPacket(player_id=7, pos=self.b.Vec3(x=x, y=72, z=8),
                                      reset_position=reset_position, on_ground=True)

    def post_move(self, x):
        return self.b.ServerPlayerPostMovePositionPacket(pos=self.b.Vec3(x=x, y=72, z=8))

    async def observe(self, packet):
        await self.observe_raw(self.bot.protocol.encode(packet))

    async def observe_raw(self, raw):
        waiting = asyncio.create_task(self.bot.packets.wait_for_packet(raw.packet_id, timeout=1))
        await asyncio.sleep(0)
        self.wire.incoming.put_nowait(write_batch([raw]))
        await waiting

    def screens(self):
        return [(packet.serverbound_loading_screen_packet_type.name, packet.loading_screen_id)
                for packet in self.wire.sent if isinstance(packet, self.b.ServerboundLoadingScreenPacket)]

    def inputs(self):
        return [packet for packet in self.wire.sent if isinstance(packet, self.b.PlayerAuthInputPacket)]

    async def test_portal_capture_delivers_the_waiters_snapshot_after_each_client_ack(self):
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            self.bot.subscribe_dimension_changes(lambda _: None)
        # BDS 1.26.66.1, protocol 2225, member over RakNet and NetherNet. Each
        # capture preserves the received ChangeDimension, MovePlayer and ACK bodies.
        captures = {
            "raknet": (
                (DimensionTransition(1, (-4.0, 101.62001037597656, -4.0), False, 0),
                 "02000080c0723dcb42000080c0000100000000",
                 "010000d0c0723dcd42000090c000000000000000000000b4c2010100002e"),
                (DimensionTransition(0, (-32.5, 100.5, -34.5), False, 1),
                 "00000002c20000c94200000ac2000101000000",
                 "01000002c2723dcb4200000ec2000000000000b4c20000b4c2010100009c03"),
            ),
            "nethernet": (
                (DimensionTransition(1, (-1.0, 101.62001037597656, 8.0), False, 0),
                 "02000080bf723dcb4200000041000100000000",
                 "01000020c0e47a2e4200008c41000000000000b4c20000b4c2010100002d"),
                (DimensionTransition(0, (-7.5, 100.5, 70.5), False, 1),
                 "000000f0c00000c94200008d42000101000000",
                 "010000f0c0723dcb4200008b42000000000000b4c20000b4c2010100009903"),
            ),
        }
        for transport, crossings in captures.items():
            with self.subTest(transport=transport):
                await self.join(runtime_id=1, transport=transport)
                try:
                    await self.check_portal_crossings(crossings)
                finally:
                    await self.bot.close()

    async def check_portal_crossings(self, crossings):
        observed = []
        self.bot.subscribe_dimension_changes(lambda transition: observed.append(
            (transition, self.bot.active_dimension_change, self.wire.sent[-1]),
        ))
        b = self.b
        client_ack = self.ack(1)
        server_ack = RawPacket(b.PlayerActionPacket.ID, bytes.fromhex("011c00000000000000"))
        for index, (expected, change_body, move_body) in enumerate(crossings):
            with self.subTest(dimension=expected.dimension_id):
                before = len(self.wire.sent)
                wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=2))
                await self.observe_raw(RawPacket(b.ChangeDimensionPacket.ID, bytes.fromhex(change_body)))
                self.assertEqual(self.bot.active_dimension_change, expected)
                self.assertEqual(self.screens()[-1], ("START_LOADING_SCREEN", expected.loading_screen_id))
                await self.observe_raw(RawPacket(b.MovePlayerPacket.ID, bytes.fromhex(move_body)))
                await self.observe(self.ack(17))
                self.assertEqual(len(self.wire.sent), before + 1)
                self.assertEqual(len(observed), index)
                self.assertFalse(wait.done())

                await self.observe_raw(server_ack)
                transition = await wait
                self.assertEqual(transition, expected)
                self.assertIs(observed[index][0], transition)
                self.assertEqual(observed[index][1:], (None, client_ack))
                self.assertEqual([type(packet) for packet in self.wire.sent[before:]], [
                    b.ServerboundLoadingScreenPacket, b.ServerboundLoadingScreenPacket, b.PlayerActionPacket,
                ])
                self.assertEqual(self.screens()[-2:], [
                    ("START_LOADING_SCREEN", expected.loading_screen_id), ("END_LOADING_SCREEN", expected.loading_screen_id),
                ])
                self.assertEqual(self.wire.sent[-1], client_ack)
                with self.assertRaises(FrozenInstanceError):
                    transition.dimension_id = 2
                await self.observe_raw(server_ack)
                await self.observe(self.moved(30, reset_position=2))
                self.assertEqual(len(observed), index + 1)
                self.assertEqual(len(self.wire.sent), before + 3)

    async def test_observer_errors_and_duplicate_registrations_preserve_wire_order(self):
        await self.join()
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, context: errors.append(context["exception"]))
        self.addCleanup(loop.set_exception_handler, previous)
        failure = RuntimeError("dimension observer failed")
        cancellation = asyncio.CancelledError()

        def fail(_transition):
            raise failure

        def cancel(_transition):
            raise cancellation

        self.bot.subscribe_dimension_changes(fail)
        self.bot.subscribe_dimension_changes(cancel)
        observed = []
        callback = observed.append
        first = self.bot.subscribe_dimension_changes(callback)
        second = self.bot.subscribe_dimension_changes(callback)
        first()
        first()
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=2))
        before = len(self.wire.sent)
        await self.observe(self.change(1, 0))
        await self.observe(self.change(0, 1, respawn=True))
        self.assertEqual(observed, [])
        self.assertFalse(wait.done())
        await self.observe(self.ack())
        self.assertEqual(observed, [DimensionTransition(0, (10, 70, 8), True, 1)])
        self.assertIs(observed[0], await wait)
        self.assertEqual(errors, [failure, cancellation])
        self.assertEqual(self.screens()[-3:], [
            ("START_LOADING_SCREEN", 0), ("START_LOADING_SCREEN", 1), ("END_LOADING_SCREEN", 1),
        ])
        self.assertEqual(self.wire.sent[before + 3:], [self.ack()])
        second()
        second()
        await self.observe(self.change(1, 2))
        await self.observe(self.ack())
        self.assertEqual(len(observed), 1)
        self.assertEqual(errors, [failure, cancellation] * 2)

    async def test_dimension_event_stays_pending_while_client_ack_is_in_flight(self):
        await self.join()
        observed = []
        self.bot.subscribe_dimension_changes(observed.append)
        await self.observe(self.change(1, 0))
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=2))
        entered, released = asyncio.Event(), asyncio.Event()

        async def hold_ack():
            if self.screens()[-1] == ("END_LOADING_SCREEN", 0):
                entered.set()
                await released.wait()

        self.wire.before_send = hold_ack
        receiving = asyncio.create_task(self.observe(self.ack()))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertTrue(self.bot.is_changing_dimension)
            self.assertEqual(observed, [])
            self.assertFalse(wait.done())
        finally:
            released.set()
            await receiving
        self.assertEqual(len(observed), 1)
        self.assertIs(observed[0], await wait)

    async def test_loading_screen_end_without_a_successful_client_ack_does_not_publish(self):
        await self.join()
        observed = []
        self.bot.subscribe_dimension_changes(observed.append)
        await self.observe(self.change(1, 0))
        failure = OSError("client acknowledgment failed")

        async def fail_ack():
            if self.screens()[-1] == ("END_LOADING_SCREEN", 0):
                raise failure

        self.wire.before_send = fail_ack
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=2))
        await asyncio.sleep(0)
        self.push(self.ack())
        self.assertEqual((await self.bot.wait_for_session_end(timeout=1)).kind, "reader_end")
        self.assertEqual(self.screens()[-1], ("END_LOADING_SCREEN", 0))
        self.assertFalse(any(isinstance(packet, self.b.PlayerActionPacket) for packet in self.wire.sent))
        with self.assertRaises(ConnectionError) as broken:
            await wait
        self.assertIs(broken.exception.__cause__, failure)
        self.assertEqual(observed, [])
        with self.assertRaisesRegex(ConnectionError, "dimension transition stream is closed"):
            self.bot.subscribe_dimension_changes(observed.append)
        with self.assertRaises(OSError) as closed:
            await self.bot.close()
        self.assertIs(closed.exception, failure)
        await self.join()
        current = []
        self.bot.subscribe_dimension_changes(current.append)
        await self.observe(self.change(1, 0))
        await self.observe(self.ack())
        self.assertEqual(observed, [])
        self.assertEqual(current, [DimensionTransition(1, (10, 70, 8), False, 0)])

    async def test_local_close_during_client_ack_stops_the_old_subscription_before_reader_teardown(self):
        await self.join()
        observed = []
        unsubscribe = self.bot.subscribe_dimension_changes(observed.append)
        await self.observe(self.change(1, 0))
        ack_entered, ack_released, ack_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        close_entered, close_released = asyncio.Event(), asyncio.Event()
        self.bot.packets.subscribe_sent(lambda packet_id: ack_sent.set() if packet_id == self.b.PlayerActionPacket.ID else None)

        async def hold_ack():
            if self.screens()[-1] == ("END_LOADING_SCREEN", 0):
                ack_entered.set()
                await ack_released.wait()

        close_player_state = self.bot._player_state.aclose

        async def hold_close():
            close_entered.set()
            await close_released.wait()
            await close_player_state()

        self.wire.before_send = hold_ack
        with patch.object(self.bot._player_state, "aclose", side_effect=hold_close):
            self.push(self.ack())
            await asyncio.wait_for(ack_entered.wait(), 1)
            closing = asyncio.create_task(self.bot.close())
            try:
                await asyncio.wait_for(close_entered.wait(), 1)
                self.assertEqual(self.bot.session_end.kind, "local_close")
                ack_released.set()
                await asyncio.wait_for(ack_sent.wait(), 1)
                self.assertEqual(self.wire.sent[-1], self.ack())
                self.assertEqual(observed, [])
            finally:
                ack_released.set()
                close_released.set()
                await closing
        unsubscribe()
        unsubscribe()

    async def test_own_ack_completes_loading_and_input_uses_the_new_position(self):
        await self.join()
        movement = self.bot._movement
        self.assertIsNone(movement.observed_feet_position)
        self.assertFalse(self.bot.is_changing_dimension)
        self.assertEqual(self.screens(), [("START_LOADING_SCREEN", None), ("END_LOADING_SCREEN", None)])
        await self.observe(self.moved(1, reset_position=2))
        self.assertFalse(self.bot.is_changing_dimension)
        feet = (1, 72 - 1.62, 8)
        self.assertEqual(movement.observed_feet_position, feet)
        await self.bot.set_move_vector(0, 1)
        await self.clock.wake_at(50)
        self.assertEqual(len(self.inputs()), 1)
        self.assertGreater(self.bot.movement_state.feet_position[2], feet[2])
        self.assertEqual(movement.observed_feet_position, feet)
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=1))
        await asyncio.sleep(0)
        await self.observe(self.change(1, 0))
        opening = DimensionTransition(1, (10, 70, 8), False, 0)
        self.assertEqual(self.bot.active_dimension_change, opening)
        self.assertTrue(self.bot.is_changing_dimension)
        self.assertEqual(self.bot.position, (10, 70, 8))
        self.assertIsNone(movement.observed_feet_position)
        await self.observe(self.b.NetworkChunkPublisherUpdatePacket())
        await self.observe(self.ack(17))
        await self.observe(self.moved(24))
        await self.observe(self.post_move(26))
        self.assertTrue(self.bot.is_changing_dimension)
        self.assertIsNone(movement.observed_feet_position)
        self.assertFalse(wait.done())
        await self.clock.wake_at(100)
        self.assertEqual(self.bot.get_tick(), 2)
        self.assertEqual(len(self.inputs()), 1)
        await self.observe(self.ack())
        self.assertEqual(await wait, opening)
        self.assertFalse(self.bot.is_changing_dimension)
        self.assertEqual(movement.observed_feet_position, (26, 72 - 1.62, 8))
        self.assertEqual(self.screens()[-2:], [("START_LOADING_SCREEN", 0), ("END_LOADING_SCREEN", 0)])
        self.assertEqual(self.wire.sent[-1], self.ack())
        await self.clock.wake_at(150)
        first = self.inputs()[-1]
        self.assertEqual((first.pos.x, first.pos.y, first.pos.z), (26, 72, 8))
        self.assertEqual(len(self.inputs()), 2)

        await self.observe(self.change(0, 1))
        await self.observe(self.ack())
        self.assertFalse(self.bot.is_changing_dimension)
        self.assertEqual(self.bot.position, (10, 70, 8))
        self.assertIsNone(movement.observed_feet_position)

    async def test_explicit_input_is_rejected_until_own_ack(self):
        await self.join()
        await self.observe(self.moved(1))
        await self.observe(self.change(1, 0))
        await self.observe(self.ack(17))
        for action, args in ((self.bot.jump, ()), (self.bot.set_sneaking, (True,))):
            with self.subTest(action=action.__name__):
                with self.assertRaisesRegex(RuntimeError, "dimension transition"):
                    await action(*args)
        self.assertFalse(self.bot.movement_state.sneaking)
        self.assertEqual(self.inputs(), [])
        await self.observe(self.post_move(26))
        await self.observe(self.ack())
        self.assertEqual(self.wire.sent[-1], self.ack())
        tick = await self.bot.jump()
        frame, = self.inputs()
        self.assertEqual((frame.client_tick, frame.pos.x, frame.pos.z), (tick, 26, 8))
        self.assertIn(self.b.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW, frame.input_data)

    async def test_first_input_uses_post_move_position_received_before_spawn(self):
        timeline = PacketTimeline()
        await self.join(self.change(1, 0), self.moved(24), self.post_move(26), self.ack(), timeline=timeline)
        self.assertFalse(self.bot.is_changing_dimension)
        self.assertEqual(self.bot.position, (26, 72, 8))
        self.assertEqual(timeline.received_count("ServerPlayerPostMovePositionPacket"), 1)
        await self.clock.wake_at(50)
        frame, = self.inputs()
        self.assertEqual((frame.pos.x, frame.pos.y, frame.pos.z), (26, 72, 8))

    async def test_startup_then_live_dimension_changes_preserve_wire_order(self):
        b = self.b
        timeline = PacketTimeline()
        await self.join(self.change(1, 0), self.moved(20), self.ack(), self.change(0, 1), timeline=timeline)
        self.assertEqual(self.screens(), [
            ("START_LOADING_SCREEN", 0), ("END_LOADING_SCREEN", 0), ("START_LOADING_SCREEN", 1),
            ("START_LOADING_SCREEN", None), ("END_LOADING_SCREEN", None),
        ])
        self.assertEqual(self.bot.active_dimension_change.dimension_id, 0)
        self.assertEqual(self.bot.position, (10, 70, 8))
        changes = []
        self.bot.subscribe_dimension_changes(changes.append)
        self.assertEqual(changes, [])
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=1))
        await asyncio.sleep(0)
        moved = self.moved(30)
        self.push(moved, self.ack())
        transition = await wait
        self.assertEqual(transition.loading_screen_id, 1)
        self.assertEqual(changes, [transition])
        self.assertIs(changes[0], transition)
        self.assertEqual(self.bot.position, (30, 72, 8))
        self.assertEqual(timeline.received_count("ChangeDimensionPacket"), 2)
        self.assertEqual(timeline.received_count("PlayerActionPacket"), 2)
        sent_actions = [packet for packet in self.wire.sent if isinstance(packet, b.PlayerActionPacket)]
        self.assertEqual(sent_actions, [self.ack(), self.ack()])

    async def test_no_screen_id_does_not_put_the_loading_position_into_movement(self):
        b = self.b
        await self.join()
        movement = self.bot._movement
        await self.observe(self.moved(1))
        self.assertEqual(movement.observed_feet_position, (1, 72 - 1.62, 8))
        await self.observe(b.RespawnPacket(state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN, runtime_id=0))
        self.assertIsNone(movement.observed_feet_position)
        await self.observe(self.change(0, None, y=32767))
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=1))
        await asyncio.sleep(0)
        await self.observe(self.ack())
        self.assertEqual(await wait, DimensionTransition(0, (10, 32767, 8), False, None))
        self.assertEqual(self.screens(), [("START_LOADING_SCREEN", None), ("END_LOADING_SCREEN", None)])
        self.assertEqual(self.wire.sent[-1], self.ack())
        await self.observe(self.post_move(10))
        await self.observe(self.moved(12))
        self.assertIsNone(movement.observed_feet_position)
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(0):
                await self.bot.jump()
        await self.clock.wake_at(50)
        self.assertEqual(self.inputs(), [])
        await self.observe(b.RespawnPacket(pos=b.Vec3(x=4, y=72, z=8), state=b.PlayerRespawnState.READY_TO_SPAWN,
                                           runtime_id=0))
        self.assertEqual(movement.observed_feet_position, (4, 72 - 1.62, 8))
        await self.clock.wake_at(100)
        self.assertEqual(self.inputs()[0].pos.x, 4)

    async def test_disconnect_wakes_only_this_sessions_waiters(self):
        await self.join()
        await self.observe(self.change(1, 0))
        wait = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=None))
        await asyncio.sleep(0)
        await self.observe(self.b.DisconnectPacket())
        with self.assertRaises(ConnectionError):
            await wait
        self.assertFalse(self.bot.is_changing_dimension)
        await self.bot.close()
        await self.join()
        self.assertFalse(self.bot.is_changing_dimension)
        await self.observe(self.ack())
        self.assertEqual(self.screens(), [("START_LOADING_SCREEN", None), ("END_LOADING_SCREEN", None)])
        with self.assertRaises(TimeoutError):
            await self.bot.wait_for_dimension_change(timeout=0)

    async def test_end_credits_finish_once_and_wait_for_the_real_return_exchange(self):
        b = self.b
        await self.join()
        before = len(self.wire.sent)
        await self.observe(self.credits())
        self.assertEqual(len(self.wire.sent), before)
        await self.observe(self.change(2, 0))
        during_entry = len(self.wire.sent)
        await self.observe(self.credits())
        self.assertEqual(len(self.wire.sent), during_entry)
        await self.observe(self.ack())
        await self.observe(self.moved(24, reset_position=2))

        future = asyncio.create_task(self.bot.wait_for_dimension_change(timeout=1))
        await asyncio.sleep(0)
        before = len(self.wire.sent)
        await self.observe(self.credits())
        await self.observe(self.credits())
        self.assertEqual(self.wire.sent[before:], [self.credits(finished=True)])
        self.assertIsNone(self.bot.active_dimension_change)
        self.assertFalse(future.done())
        self.assertEqual(self.bot.dimension_bounds.dimension_id, 2)
        self.assertEqual(self.bot.position, (24, 72, 8))

        await self.observe(b.RespawnPacket(state=b.PlayerRespawnState.SEARCHING_FOR_SPAWN, runtime_id=0))
        await self.observe(self.change(0, 1, respawn=True))
        await self.observe(self.credits())
        await self.observe(self.ack(17))
        self.assertFalse(future.done())
        await self.observe(self.ack())
        self.assertEqual(await future, DimensionTransition(0, (10, 70, 8), True, 1))
        await self.observe(b.RespawnPacket(pos=b.Vec3(x=8, y=71.62, z=8), state=b.PlayerRespawnState.READY_TO_SPAWN,
                                           runtime_id=0))
        await self.observe(self.moved(8, reset_position=2))
        await self.observe(self.credits())
        sent = self.wire.sent[before:]
        self.assertEqual([type(packet) for packet in sent], [
            b.ShowCreditsPacket, b.ServerboundLoadingScreenPacket,
            b.ServerboundLoadingScreenPacket, b.PlayerActionPacket,
        ])
        self.assertEqual(sent[0], self.credits(finished=True))
        self.assertEqual(self.screens()[-2:], [("START_LOADING_SCREEN", 1), ("END_LOADING_SCREEN", 1)])
        self.assertEqual(sent[-1], self.ack())

    async def test_end_entry_rearms_credits_without_rearming_a_same_dimension_update(self):
        await self.join(dimension=2)
        await self.observe(self.credits())
        await self.observe(self.change(2, None))
        await self.observe(self.ack())
        await self.observe(self.credits())
        self.assertEqual([p for p in self.wire.sent if isinstance(p, self.b.ShowCreditsPacket)],
                         [self.credits(finished=True)])
        await self.observe(self.change(0, None))
        await self.observe(self.ack())
        await self.observe(self.change(2, None))
        await self.observe(self.ack())
        await self.observe(self.credits())
        self.assertEqual([p for p in self.wire.sent if isinstance(p, self.b.ShowCreditsPacket)],
                         [self.credits(finished=True)] * 2)

    async def test_end_credits_ignore_pre_spawn_foreign_finished_and_closed_session_packets(self):
        await self.join(self.credits(), dimension=2)
        self.assertFalse(any(isinstance(p, self.b.ShowCreditsPacket) for p in self.wire.sent))
        before = len(self.wire.sent)
        await self.observe(self.credits(17))
        await self.observe(self.credits(finished=True))
        self.assertEqual(len(self.wire.sent), before)
        await self.observe(self.credits())
        self.assertEqual(self.wire.sent[before:], [self.credits(finished=True)])
        session, original = self.bot._session, self.wire
        await self.observe(self.b.DisconnectPacket())
        await self.bot.close()
        before = len(original.sent)
        await session._receive_dimension_packet(self.bot.protocol.encode(self.credits()))
        self.assertEqual(len(original.sent), before)
        await self.join(dimension=2)
        await self.observe(self.credits())
        self.assertEqual([p for p in self.wire.sent if isinstance(p, self.b.ShowCreditsPacket)],
                         [self.credits(finished=True)])

    async def test_legacy_protocol_keeps_credits_unanswered(self):
        self.bot = Bot("LegacyDimensionTraveler", protocol=2193)
        self.addAsyncCleanup(self.bot.close)
        self.b = self.bot.protocol.binding
        await self.join(dimension=2)
        before = len(self.wire.sent)
        await self.observe(self.credits())
        self.assertEqual(len(self.wire.sent), before)
