import asyncio
from dataclasses import FrozenInstanceError
import unittest
from unittest.mock import AsyncMock, patch

from endpilot import Bot, JoinFailureDetails, LoginRefused, ResourcePackError, WorldStart, WorldStartDeclined
from endpilot.movement import Movement
from endpilot.protocol import Protocol, read_batch, write_batch
from endpilot.qa import PacketTimeline
from test_join import _online_identity
from test_scheduled_input import Wire


class SpawnEventTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Bot("SpawnProbe")
        self.b = self.bot.protocol.binding
        self.addAsyncCleanup(self.bot.close)

    def push(self, wire, *packets):
        wire.incoming.put_nowait(write_batch(map(wire.protocol.encode, packets)))

    def wire(self, *before_spawn, after_spawn=(), spawn=True, start=None):
        b = self.b
        wire = Wire(self.bot.protocol)
        wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        if start is None:
            start = b.StartGamePacket(runtime_id=42, entity_id=7)
        status = (b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),) if spawn else ()
        self.push(wire, start, *before_spawn, *status, *after_spawn)
        return wire

    def actor(self, event, runtime_id=42):
        return self.b.ActorEventPacket(runtime_id=runtime_id, event_id=event)

    def respawn_packet(self, state):
        b = self.b
        return b.RespawnPacket(runtime_id=0, state=state, pos=b.Vec3(x=1.25, y=65.0, z=-2.0))

    async def connect(self, wire, *, online=False, timeline=None, **options):
        with patch("endpilot.transport.nethernet.connect", return_value=wire):
            if online:
                with patch("endpilot.bot.acquire_online_identity", return_value=_online_identity()):
                    await self.bot.join_nethernet(
                        "http://127.0.0.1:19132", timeout=1, credential_provider=object(), timeline=timeline, **options,
                    )
            else:
                await self.bot.join_nethernet("http://127.0.0.1:19132", timeout=1, timeline=timeline, **options)

    async def processed(self, wire, *packets):
        waiter = asyncio.create_task(self.bot.packets.wait_for_packet(self.b.SetHealthPacket.ID, timeout=1))
        await asyncio.sleep(0)
        self.push(wire, *packets, self.b.SetHealthPacket(health=20))
        await waiter

    def announced_world(self, own, world, *, dimension=1, difficulty=None):
        b = self.b
        return b.StartGamePacket(runtime_id=42, entity_id=7, entity_game_type=own, settings=b.LevelSettings(
            game_type=world, game_difficulty=b.Difficulty.HARD if difficulty is None else difficulty,
            spawn_settings=b.SpawnSettings(dimension=dimension),
        ))

    def assert_world_join_stopped(self, bot, wire, timeline):
        self.assertTrue(wire.closed)
        self.assertEqual(timeline.sent_count("SetLocalPlayerAsInitializedPacket"), 0)
        self.assertIsNone(bot.game_mode)
        self.assertIsNone(bot.world_difficulty)
        self.assertIsNone(bot.session_end)
        with self.assertRaisesRegex(RuntimeError, "has not joined"):
            _ = bot.packets

    async def test_world_start_precedes_the_next_packet_and_response_for_each_join_entry(self):
        b = self.b
        mode = b.GameType
        for entry, own, game_mode, split, duplicate in (
            ("nethernet", mode.SURVIVAL, mode.SURVIVAL, False, False),
            ("raknet", mode.DEFAULT, mode.CREATIVE, True, False),
            ("address", mode.UNDEFINED, None, False, True),
        ):
            with self.subTest(entry=entry):
                timeline = PacketTimeline()
                first = self.announced_world(own, mode.CREATIVE)
                later = self.announced_world(mode.ADVENTURE, mode.SURVIVAL, dimension=2, difficulty=b.Difficulty.EASY)
                wire = self.wire(*((later,) if duplicate else ()), spawn=not split, start=first)
                observed = asyncio.Event()
                events = []

                def admit(world):
                    self.assertEqual(world, WorldStart(3, game_mode, 1))
                    self.assertIs(world.game_mode, game_mode)
                    with self.assertRaises(FrozenInstanceError):
                        world.dimension_id = 2
                    self.assertEqual(timeline.received_count("StartGamePacket"), 1)
                    self.assertEqual(timeline.received_count("PlayStatusPacket"), 0)
                    self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 0)
                    self.assertIsNone(self.bot.world_difficulty)
                    with self.assertRaisesRegex(RuntimeError, "has not joined"):
                        _ = self.bot.packets
                    events.append(world)
                    observed.set()
                    return True if split else None

                unsubscribe = self.bot.subscribe_spawns(events.append)
                method = getattr(self.bot, f"join_{entry}")
                endpoint = {"nethernet": "http://127.0.0.1:19132", "raknet": "127.0.0.1",
                            "address": "raknet://127.0.0.1:19132"}[entry]
                transport = "nethernet" if entry == "nethernet" else "raknet"
                try:
                    with patch(f"endpilot.transport.{transport}.connect", return_value=wire):
                        joining = asyncio.create_task(method(endpoint, timeline=timeline, on_world_start=admit))
                        if split:
                            await asyncio.wait_for(observed.wait(), 1)
                            self.assertEqual(timeline.sent_count("SetLocalPlayerAsInitializedPacket"), 0)
                            wire.push(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
                        await asyncio.wait_for(joining, 1)
                    self.assertEqual(events, [WorldStart(3, game_mode, 1), "initial"])
                    self.assertIs(self.bot.game_mode, mode.ADVENTURE if duplicate else game_mode)
                    self.assertEqual(timeline.sent_count("SetLocalPlayerAsInitializedPacket"), 1)
                    if duplicate:
                        self.assertEqual(timeline.received_count("StartGamePacket"), 2)
                finally:
                    unsubscribe()
                    await self.bot.close()

    async def test_declining_a_buffered_world_does_not_publish_auto_protocol_and_can_retry(self):
        protocol = Protocol(2193)
        bot = Bot(protocol=None)
        self.addAsyncCleanup(bot.close)
        b = protocol.binding

        def candidate():
            wire = Wire(protocol)
            wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
            self.push(wire, b.StartGamePacket(runtime_id=42, entity_id=7),
                      b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
            return wire

        declined, accepted = candidate(), candidate()
        spawns = []
        bot.subscribe_spawns(spawns.append)
        timeline = PacketTimeline()
        with (
            patch("endpilot.transport.raknet.advertised_protocol", return_value=2193) as discover,
            patch("endpilot.transport.raknet.connect", side_effect=[declined, accepted]) as connect,
        ):
            with self.assertRaises(WorldStartDeclined) as stopped:
                await bot.join_address("raknet://127.0.0.1:19132", on_world_start=lambda _: False, timeline=timeline)
            self.assertFalse(hasattr(stopped.exception, "join_failure"))
            self.assert_world_join_stopped(bot, declined, timeline)
            self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 0)
            self.assertEqual(timeline.received_count("PlayStatusPacket"), 0)
            self.assertEqual(bot.protocol.number, 2225)
            self.assertEqual(spawns, [])
            self.assertEqual((discover.await_count, connect.await_count), (1, 1))

            await bot.join_address("raknet://127.0.0.1:19132", on_world_start=lambda _: True)
            self.assertEqual(spawns, ["initial"])
            self.assertEqual(bot.protocol.number, 2193)
            self.assertEqual((discover.await_count, connect.await_count), (2, 2))

    async def test_world_start_application_errors_keep_their_identity_without_address_fallback(self):
        wire, timeline = self.wire(), PacketTimeline()
        failure = ConnectionResetError("application decision failed")
        cause = ValueError("original application cause")
        spawns = []
        self.bot.subscribe_spawns(spawns.append)

        def decide(_):
            raise failure from cause

        with (
            patch("endpilot.transport.nethernet.connect", return_value=wire) as nethernet,
            patch("endpilot.transport.raknet.connect", new_callable=AsyncMock) as raknet,
            self.assertRaises(ConnectionResetError) as caught,
        ):
            await self.bot.join_address("127.0.0.1:19132", on_world_start=decide, timeline=timeline)
        self.assertIs(caught.exception, failure)
        self.assertIs(failure.__cause__, cause)
        self.assertIsNone(timeline.disconnect_reason())
        self.assertFalse(hasattr(failure, "join_failure"))
        self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 0)
        self.assertEqual(timeline.received_count("PlayStatusPacket"), 0)
        self.assertEqual(spawns, [])
        nethernet.assert_awaited_once()
        raknet.assert_not_awaited()
        self.assert_world_join_stopped(self.bot, wire, timeline)

    async def test_world_start_rejects_non_boolean_results_and_closes_an_async_callback_result(self):
        async def async_decision(_):
            self.fail("the asynchronous callback was awaited")

        coroutines = []

        def returns_coroutine(world):
            result = async_decision(world)
            coroutines.append(result)
            return result

        for handler in (lambda _: 1, lambda _: 0, async_decision, returns_coroutine):
            wire, timeline = self.wire(), PacketTimeline()
            with self.assertRaisesRegex(TypeError, "on_world_start must synchronously return") as caught:
                await self.connect(wire, on_world_start=handler, timeline=timeline)
            self.assertFalse(hasattr(caught.exception, "join_failure"))
            self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 0)
            self.assert_world_join_stopped(self.bot, wire, timeline)
        result, = coroutines
        self.assertIsNone(result.cr_frame)

    async def test_world_start_delivers_cancellation_before_a_buffered_spawn(self):
        for address in (False, True):
            wire, timeline = self.wire(), PacketTimeline()
            spawns, decisions = [], []
            unsubscribe = self.bot.subscribe_spawns(spawns.append)
            loop = asyncio.get_running_loop()

            def admit(world):
                decisions.append(world)
                loop.call_soon(joining.cancel, "cancelled during world admission")

            method = self.bot.join_address if address else self.bot.join_nethernet
            try:
                with patch("endpilot.transport.nethernet.connect", return_value=wire):
                    joining = asyncio.create_task(method("http://127.0.0.1:19132", on_world_start=admit, timeline=timeline))
                    with self.assertRaisesRegex(asyncio.CancelledError, "cancelled during world admission"):
                        await joining
                self.assertEqual(len(decisions), 1)
                self.assertEqual(spawns, [])
                self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 0)
                self.assertEqual(timeline.received_count("PlayStatusPacket"), 0)
                self.assert_world_join_stopped(self.bot, wire, timeline)
            finally:
                unsubscribe()

    async def test_world_start_waits_for_pack_validation_and_keeps_later_server_refusal(self):
        b = self.b
        pending = self.wire()
        handshake = pending.incoming.get_nowait()
        start_and_spawn = pending.incoming.get_nowait()
        pending.incoming.put_nowait(handshake)
        pending.push(b.ResourcePacksInfoPacket())
        pending.incoming.put_nowait(start_and_spawn)
        decisions = []
        timeline = PacketTimeline()
        with self.assertRaisesRegex(ResourcePackError, "before resource-pack negotiation completed"):
            await self.connect(pending, on_world_start=decisions.append, timeline=timeline)
        self.assertEqual(decisions, [])
        self.assert_world_join_stopped(self.bot, pending, timeline)

        wire = self.wire(after_spawn=(b.DisconnectPacket(),), spawn=False)
        timeline = PacketTimeline()
        with self.assertRaises(LoginRefused) as refused:
            await self.connect(wire, on_world_start=decisions.append, timeline=timeline)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(timeline.sent_count("RequestChunkRadiusPacket"), 1)
        self.assertEqual(refused.exception.join_failure, JoinFailureDetails(
            "nethernet_http", "login", "bedrock_refusal", "bedrock_reason", refused.exception.reason_name,
        ))
        self.assert_world_join_stopped(self.bot, wire, timeline)

    async def test_initial_waits_for_initialize_and_precedes_later_packets_in_the_spawn_batch(self):
        b = self.b
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        self.addCleanup(loop.set_task_factory, original_factory)
        for eager, online in ((False, False), (True, False), (False, True)):
            with self.subTest(eager=eager, online=online):
                loop.set_task_factory(asyncio.eager_task_factory if eager else original_factory)
                wire = self.wire(
                    self.respawn_packet(b.PlayerRespawnState.READY_TO_SPAWN),
                    self.actor(b.ActorEvent.DEATH), b.SetHealthPacket(health=17),
                    after_spawn=(
                        self.actor(b.ActorEvent.SPAWN_ALIVE),
                        b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
                        b.SetHealthPacket(health=14), self.actor(b.ActorEvent.DEATH),
                        self.actor(b.ActorEvent.SPAWN_ALIVE), b.SetHealthPacket(health=15),
                    ),
                )
                entered, allow_send, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
                original_send = wire.send
                events = []

                async def pause_initialize(batch):
                    if any(raw.packet_id == b.SetLocalPlayerAsInitializedPacket.ID for raw in read_batch(batch)):
                        entered.set()
                        await allow_send.wait()
                    await original_send(batch)

                def observe_health(raw):
                    if raw.packet_id == b.SetHealthPacket.ID:
                        events.append(("health", self.bot.health))
                        if self.bot.health == 15:
                            drained.set()

                def spawned(kind):
                    if kind == "initial":
                        self.assertIsNotNone(self.bot.scoreboard)
                        self.assertEqual(
                            [packet.player_id for packet in wire.sent
                             if isinstance(packet, b.SetLocalPlayerAsInitializedPacket)], [42],
                        )
                        self.bot.packets.subscribe_raw(observe_health)
                    events.append((kind, self.bot.health))

                unsubscribe = self.bot.subscribe_spawns(spawned)
                with patch.object(wire, "send", new=pause_initialize):
                    joining = asyncio.create_task(self.connect(wire, online=online))
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        self.assertEqual(events, [])
                        allow_send.set()
                        await joining
                        await asyncio.wait_for(drained.wait(), 1)
                        self.assertEqual(events, [
                            ("initial", 17.0), ("health", 14.0), ("respawn", 14.0), ("health", 15.0),
                        ])
                    finally:
                        unsubscribe()
                        joining.cancel()
                        await asyncio.gather(joining, return_exceptions=True)
                        await self.bot.close()

    async def test_initial_precedes_first_read_and_buffered_disconnect_observations(self):
        b = self.b
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        self.addCleanup(loop.set_task_factory, original_factory)
        for eager, online in ((False, True), (True, False), (True, True)):
            loop.set_task_factory(asyncio.eager_task_factory if eager else original_factory)
            for eof in (False, True):
                with self.subTest(eager=eager, online=online, eof=eof):
                    timeline = PacketTimeline()
                    wire = self.wire(after_spawn=() if eof else (b.DisconnectPacket(),))
                    if eof:
                        wire.incoming.put_nowait(EOFError("first play read"))
                    observed = []

                    def spawned(kind):
                        observed.append((
                            kind, self.bot.session_end, timeline.received_count("DisconnectPacket"),
                            timeline.disconnect_reason(), wire.incoming.qsize(),
                        ))

                    unsubscribe = self.bot.subscribe_spawns(spawned)
                    try:
                        await self.connect(wire, online=online, timeline=timeline)
                        self.assertEqual(observed, [("initial", None, 0, None, int(eof))])
                        end = await self.bot.wait_for_session_end(timeout=1)
                        if eof:
                            self.assertEqual((end.kind, end.error_type), ("reader_end", "EOFError"))
                        else:
                            self.assertEqual(end.kind, "server_disconnect")
                            self.assertEqual(timeline.received_count("DisconnectPacket"), 1)
                    finally:
                        unsubscribe()
                        if eof:
                            with self.assertRaisesRegex(EOFError, "first play read"):
                                await self.bot.close()
                        else:
                            await self.bot.close()

    async def test_cancelled_online_assembly_leaves_post_spawn_packets_unread(self):
        b = self.b
        timeline = PacketTimeline()
        wire = self.wire(after_spawn=(b.DisconnectPacket(),))
        events = []
        self.bot.subscribe_spawns(events.append)
        original_start = self.bot._start_session

        def cancel_after_assembly(session, **options):
            original_start(session, **options)
            joining.cancel()

        with patch.object(self.bot, "_start_session", new=cancel_after_assembly):
            joining = asyncio.create_task(self.connect(wire, online=True, timeline=timeline))
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(joining, 10)
        self.assertTrue(wire.closed)
        self.assertEqual(events, [])
        self.assertEqual(timeline.received_count("DisconnectPacket"), 0)

    async def test_initial_callback_can_close_and_rejoin_before_the_old_reader_is_released(self):
        self.bot = bot = Bot(protocol=None)
        self.addAsyncCleanup(bot.close)
        b = self.b
        before, after = PacketTimeline(), PacketTimeline()
        first = self.wire(after_spawn=(b.SetHealthPacket(health=16),))
        replacement = self.wire(after_spawn=(b.SetHealthPacket(health=19),))
        loop = asyncio.get_running_loop()
        self.addCleanup(loop.set_task_factory, loop.get_task_factory())
        loop.set_task_factory(asyncio.eager_task_factory)
        closing = rejoining = None
        spawns = []
        read_replacement = asyncio.Event()

        def observe_tail(raw):
            if raw.packet_id == b.SetHealthPacket.ID:
                read_replacement.set()

        def observe_spawn(kind):
            nonlocal closing, rejoining
            packets = bot.packets
            spawns.append((kind, packets.transport, bot.protocol is packets.protocol))
            if packets.transport is first:
                closing = asyncio.create_task(bot.close())
                rejoining = asyncio.create_task(bot.join_raknet("127.0.0.1", timeline=after))
            else:
                packets.subscribe_raw(observe_tail)

        bot.subscribe_spawns(observe_spawn)
        with (
            patch("endpilot.transport.raknet.advertised_protocol", return_value=2225),
            patch("endpilot.transport.raknet.connect", side_effect=[first, replacement]),
        ):
            async with asyncio.timeout(4):
                try:
                    await bot.join_raknet("127.0.0.1", timeline=before)
                    await closing
                    await rejoining
                    await read_replacement.wait()
                    self.assertEqual(spawns, [("initial", first, True), ("initial", replacement, True)])
                    self.assertTrue(first.closed)
                    self.assertFalse(replacement.closed)
                    self.assertEqual(before.received_count("SetHealthPacket"), 0)
                    self.assertEqual(after.received_count("SetHealthPacket"), 1)
                    self.assertEqual(bot.health, 19)
                finally:
                    tasks = tuple(task for task in (closing, rejoining) if task is not None)
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def test_two_deaths_in_one_batch_ignore_duplicates_and_other_actors(self):
        b = self.b
        wire = self.wire()
        await self.connect(wire)
        events = []
        self.bot.subscribe_spawns(lambda kind: events.append((kind, self.bot.health)))
        self.assertEqual(events, [])
        death, alive = b.ActorEvent.DEATH, b.ActorEvent.SPAWN_ALIVE
        await self.processed(
            wire, self.actor(alive), self.actor(death, 43), self.actor(alive, 43),
            b.SetHealthPacket(health=0), b.SetHealthPacket(health=18), self.actor(alive),
            b.ChangeDimensionPacket(dimension_id=1, loading_screen_id=9, pos=b.Vec3(x=1.0, y=64.0, z=2.0)),
            b.PlayerActionPacket(action=b.PlayerActionType.CHANGE_DIMENSION_ACK, runtime_id=42),
            self.actor(alive), self.actor(death), self.actor(death), self.actor(alive, 43),
            b.SetHealthPacket(health=11), self.actor(alive), self.actor(alive),
            self.actor(death), b.SetHealthPacket(health=12), self.actor(alive), self.actor(alive),
        )
        self.assertEqual(events, [("respawn", 11.0), ("respawn", 12.0)])

    async def test_subscriptions_are_independent_reentrant_and_isolate_callback_errors(self):
        b = self.b
        observed, late, once = [], [], []
        duplicate = observed.append

        def first(kind):
            once.append(kind)
            remove_first()
            remove_first()
            self.bot.subscribe_spawns(late.append)

        def fails(kind):
            if kind == "initial":
                raise ValueError("broken initial observer")
            raise asyncio.CancelledError("broken respawn observer")

        remove_first = self.bot.subscribe_spawns(first)
        self.bot.subscribe_spawns(fails)
        remove_duplicate = self.bot.subscribe_spawns(duplicate)
        self.bot.subscribe_spawns(duplicate)
        wire = self.wire()
        with patch.object(asyncio.get_running_loop(), "call_exception_handler") as report:
            await self.connect(wire)
            self.assertEqual(observed, ["initial", "initial"])
            self.assertEqual(late, [])
            remove_duplicate()
            remove_duplicate()
            await self.processed(wire, self.actor(b.ActorEvent.DEATH), self.actor(b.ActorEvent.SPAWN_ALIVE))
        self.assertEqual(once, ["initial"])
        self.assertEqual(observed, ["initial", "initial", "respawn"])
        self.assertEqual(late, ["respawn"])
        self.assertEqual([type(call.args[0]["exception"]) for call in report.call_args_list],
                         [ValueError, asyncio.CancelledError])

    async def test_close_and_rejoin_during_old_reader_drain_keep_death_state_local(self):
        b = self.b
        events = []
        self.bot.subscribe_spawns(events.append)
        first = self.wire()
        await self.connect(first)
        await self.processed(first, self.actor(b.ActorEvent.DEATH))
        old_packets = self.bot.packets
        old_state = self.bot._player_state
        detached, release = asyncio.Event(), asyncio.Event()
        original_drain = old_state.aclose

        async def pause_drain():
            detached.set()
            await release.wait()
            await original_drain()

        with patch.object(old_state, "aclose", new=pause_drain):
            closing = asyncio.create_task(self.bot.close())
            try:
                await asyncio.wait_for(detached.wait(), 1)
                replacement = self.wire()
                await self.connect(replacement)
                old_observation = asyncio.create_task(old_packets.wait_for_packet(b.ActorEventPacket.ID, timeout=1))
                await asyncio.sleep(0)
                first.push(self.actor(b.ActorEvent.SPAWN_ALIVE))
                await old_observation
                await self.processed(replacement, self.actor(b.ActorEvent.SPAWN_ALIVE))
                self.assertEqual(events, ["initial", "initial"])
                await self.processed(replacement, self.actor(b.ActorEvent.DEATH), self.actor(b.ActorEvent.SPAWN_ALIVE))
                self.assertEqual(events, ["initial", "initial", "respawn"])
            finally:
                release.set()
                await closing
        self.assertTrue(first.closed)
        self.assertFalse(replacement.closed)

    async def test_plugin_installs_one_spawn_subscription_across_rejoins(self):
        installations = []
        events = []

        def observe_spawns(bot):
            installations.append(bot)
            bot.subscribe_spawns(events.append)

        self.bot.load_plugin(observe_spawns)
        self.bot.load_plugins([observe_spawns])
        for expected in (["initial"], ["initial", "initial"]):
            await self.connect(self.wire())
            self.assertTrue(self.bot.has_plugin(observe_spawns))
            self.assertEqual(installations, [self.bot])
            self.assertEqual(events, expected)
            await self.bot.close()

    async def test_failed_or_refused_joins_do_not_publish_and_subscription_survives(self):
        b = self.b
        events = []
        self.bot.subscribe_spawns(events.append)
        refused = self.wire(self.actor(b.ActorEvent.DEATH), b.DisconnectPacket(), spawn=False)
        with self.assertRaises(LoginRefused):
            await self.connect(refused)
        self.assertTrue(refused.closed)
        self.assertEqual(events, [])

        unsent = self.wire()
        original_send = unsent.send

        async def fail_initialize(batch):
            if any(raw.packet_id == b.SetLocalPlayerAsInitializedPacket.ID for raw in read_batch(batch)):
                raise OSError("initialize send failed")
            await original_send(batch)

        with patch.object(unsent, "send", new=fail_initialize):
            with self.assertRaisesRegex(OSError, "initialize send failed"):
                await self.connect(unsent)
        self.assertTrue(unsent.closed)
        self.assertEqual(events, [])

        unassembled = self.wire(after_spawn=(self.actor(b.ActorEvent.DEATH), self.actor(b.ActorEvent.SPAWN_ALIVE)))
        original_start = Movement.start

        def fail_after_start(movement, **options):
            original_start(movement, **options)
            raise RuntimeError("assembly failed")

        with patch.object(Movement, "start", new=fail_after_start):
            with self.assertRaisesRegex(RuntimeError, "assembly failed"):
                await self.connect(unassembled)
        self.assertTrue(unassembled.closed)
        self.assertEqual(events, [])
        await self.connect(self.wire())
        self.assertEqual(events, ["initial"])

    async def test_manual_and_automatic_handshakes_publish_only_on_spawn_alive(self):
        b = self.b
        states = b.PlayerRespawnState
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                self.bot = Bot("SpawnProbe", auto_respawn=automatic)
                self.addAsyncCleanup(self.bot.close)
                wire = self.wire()
                events = []
                self.bot.subscribe_spawns(events.append)
                await self.connect(wire)
                sent = asyncio.Queue()
                self.bot.packets.subscribe_sent(
                    lambda packet_id: sent.put_nowait(packet_id)
                    if packet_id in (b.RespawnPacket.ID, b.PlayerActionPacket.ID) else None,
                )
                manual = None if automatic else asyncio.create_task(self.bot.respawn(timeout=1))
                try:
                    await self.processed(wire, self.actor(b.ActorEvent.DEATH),
                                         self.respawn_packet(states.SEARCHING_FOR_SPAWN))
                    self.assertEqual(await asyncio.wait_for(sent.get(), 1), b.RespawnPacket.ID)
                    self.assertEqual(events, ["initial"])
                    await self.processed(wire, self.respawn_packet(states.READY_TO_SPAWN))
                    self.assertEqual(await asyncio.wait_for(sent.get(), 1), b.PlayerActionPacket.ID)
                    if manual is not None:
                        self.assertEqual(await manual, (1.25, 65.0, -2.0))
                    self.assertEqual(events, ["initial"])
                    await self.processed(wire, self.actor(b.ActorEvent.SPAWN_ALIVE))
                    self.assertEqual(events, ["initial", "respawn"])
                finally:
                    if manual is not None:
                        manual.cancel()
                        await asyncio.gather(manual, return_exceptions=True)
                    await self.bot.close()
