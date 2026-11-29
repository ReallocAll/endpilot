import asyncio
import base64
import hashlib
from importlib.util import find_spec
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

from bedrock_protocol import EncodeError, TextPacketType, nbt
from cryptography.hazmat.primitives.asymmetric import ec

from endpilot import Bot
from endpilot.blocks import Blocks
from endpilot.compression import PacketConnection
from endpilot.login import LoginRefused
from endpilot.protocol import Protocol, RawPacket, read_batch
from endpilot.qa import PacketTimeline
from endpilot.qa_terrain import _TerrainObserver
from test_join import _online_identity
from test_online_join import ec_token
from test_scheduled_input import ManualClock, Wire
from test_skin import _jwt_claims


class SessionProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_protocol_is_sent_on_both_transports_without_discovery(self):
        for transport, connect, address, version in (
            ("nethernet", Bot.join_nethernet, ("http://127.0.0.1:20232",), 2193),
            ("raknet", Bot.join_raknet, ("127.0.0.1", 20232), 2225),
        ):
            with self.subTest(transport=transport):
                bot = Bot("Probe", protocol=version)
                self.addAsyncCleanup(bot.close)
                configured = bot.protocol
                wire = Wire(configured)
                b = wire.protocol.binding
                for packet in (
                    b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
                    b.StartGamePacket(runtime_id=13, entity_id=27),
                    b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
                ):
                    wire.push(packet)
                with (
                    patch(f"endpilot.transport.{transport}.advertised_protocol", side_effect=TimeoutError) as advertise,
                    patch(f"endpilot.transport.{transport}.connect", return_value=wire),
                ):
                    await connect(bot, *address)
                advertise.assert_not_awaited()
                request, login = wire.sent[:2]
                self.assertIsInstance(request, b.RequestNetworkSettingsPacket)
                self.assertIsInstance(login, b.LoginPacket)
                self.assertEqual((request.client_network_version, login.client_network_version), (version, version))
                self.assertIs(bot.protocol, configured)
                self.assertIs(bot.packets.protocol, configured)
                await bot.close()
                self.assertTrue(wire.closed)

    async def test_automatic_raknet_reselects_and_only_publishes_successful_sessions(self):
        host, port = "127.0.0.1", 20232
        bot = Bot("Probe", protocol=None)
        self.addAsyncCleanup(bot.close)
        initial_protocol = bot.protocol
        self.assertEqual(initial_protocol.number, 2225)

        def wire_for(number, *, refused=False):
            wire = Wire(Protocol(number))
            binding = wire.protocol.binding
            wire.push(binding.NetworkSettingsPacket(compression_algorithm=binding.PacketCompressionAlgorithm.NONE))
            if refused:
                wire.push(binding.DisconnectPacket(reason=binding.DisconnectFailReason.KICKED))
            else:
                wire.push(binding.StartGamePacket(runtime_id=13, entity_id=27))
                wire.push(binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN))
            return wire

        def check_packets(wire, number):
            request, login = wire.sent[:2]
            self.assertIsInstance(request, wire.protocol.binding.RequestNetworkSettingsPacket)
            self.assertIsInstance(login, wire.protocol.binding.LoginPacket)
            self.assertEqual((request.client_network_version, login.client_network_version), (number, number))

        older = wire_for(2193)
        refused = wire_for(2225, refused=True)
        fallback = wire_for(2225)
        with (
            patch("endpilot.transport.raknet.advertised_protocol",
                  side_effect=[99999, 2193, 2225, TimeoutError("no pong")]) as discover,
            patch("endpilot.transport.raknet.connect", side_effect=[older, refused, fallback]) as dial,
        ):
            with self.assertRaisesRegex(ValueError, "unsupported Bedrock protocol 99999"):
                await bot.join_raknet(host, port)
            self.assertIs(bot.protocol, initial_protocol)
            dial.assert_not_awaited()

            await bot.join_address(f"raknet://{host}:{port}")
            check_packets(older, 2193)
            last_joined = bot.protocol
            self.assertIs(last_joined, bot.packets.protocol)
            self.assertEqual(last_joined.number, 2193)
            await bot.close()
            self.assertTrue(older.closed)
            self.assertIs(bot.protocol, last_joined)

            with self.assertRaises(LoginRefused):
                await bot.join_raknet(host, port)
            check_packets(refused, 2225)
            self.assertTrue(refused.closed)
            self.assertIs(bot.protocol, last_joined)
            self.assertIsNone(bot.reported_server_version)

            identity = _online_identity()
            provider = object()
            with patch("endpilot.bot.acquire_online_identity", return_value=identity) as acquire:
                await bot.join_raknet(host, port, timeout=4, credential_provider=provider)
            acquire.assert_awaited_once_with(provider)
            check_packets(fallback, 2225)
            login = fallback.sent[1]
            auth_length = int.from_bytes(login.connection_request[:4], "little")
            auth = json.loads(login.connection_request[4:4 + auth_length])
            self.assertEqual(auth["AuthenticationType"], 0)
            self.assertIs(bot.identity, identity)
            self.assertEqual(bot.protocol.number, 2225)
            self.assertIs(bot.protocol, bot.packets.protocol)
            self.assertEqual(discover.await_count, 4)
            discover.assert_awaited_with(host, port, timeout=2)

    async def test_raknet_protocol_discovery_reads_the_pong_and_propagates_timeout(self):
        from endpilot.transport.raknet import advertised_protocol

        host, port = "127.0.0.1", 20232
        pong = SimpleNamespace(data=b"MCPE;Local world;2193;1.26.0")
        ping = AsyncMock(side_effect=[pong, TimeoutError])
        peer = SimpleNamespace(ping=ping, close=AsyncMock())
        with patch("endpilot.transport.raknet._create_peer", return_value=peer):
            self.assertEqual(await advertised_protocol(host, port), 2193)
            ping.assert_awaited_once_with((host, port))
            with self.assertRaisesRegex(TimeoutError, "RakNet protocol discovery timed out"):
                await advertised_protocol(host, port)
            self.assertEqual(ping.await_count, 2)
            self.assertEqual(peer.close.await_count, 2)

    @unittest.skipUnless(find_spec("aiohttp"), "install the nethernet extra")
    async def test_nethernet_protocol_discovery_rejects_missing_metadata(self):
        from aiohttp import web

        from endpilot.transport.nethernet import advertised_protocol

        async def advertisement(_request):
            return web.json_response({})

        app = web.Application()
        app.router.add_get("/v1/join", advertisement)
        server = web.AppRunner(app)
        await server.setup()
        self.addAsyncCleanup(server.cleanup)
        await web.TCPSite(server, "127.0.0.1", 0).start()
        port = server.addresses[0][1]
        with self.assertRaisesRegex(ValueError, "has no valid protocol"):
            await advertised_protocol(f"http://127.0.0.1:{port}")


class SuppliedTransportTests(unittest.IsolatedAsyncioTestCase):
    address = "logical relay/Realm B?keep=CASE"

    def setUp(self):
        self.bot = Bot("RelayPlayer")
        self.addAsyncCleanup(self.bot.close)

    @staticmethod
    def wire(number=2225, *, settings=True, spawn=True):
        wire = Wire(Protocol(number))
        wire.close = AsyncMock(wraps=wire.close)
        b = wire.protocol.binding
        if settings:
            wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        if spawn:
            wire.push(b.StartGamePacket(runtime_id=13, entity_id=27))
            wire.push(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        return wire

    @staticmethod
    def login_claims(packet):
        request = packet.connection_request
        size = int.from_bytes(request[:4], "little")
        return json.loads(request[4:4 + size]), _jwt_claims(request[8 + size:])

    async def test_supplied_transport_uses_the_existing_login_and_never_dials(self):
        for configured, number in ((2193, 2193), (None, 2225)):
            with self.subTest(configured=configured):
                bot = Bot("RelayPlayer", protocol=configured)
                self.addAsyncCleanup(bot.close)
                previous = bot.protocol
                wire = self.wire(number)
                b = wire.protocol.binding
                spawns, worlds = [], []
                bot.subscribe_spawns(lambda kind: spawns.append((kind, bot.protocol, bot.packets.protocol)))
                timeline = PacketTimeline()
                with (
                    patch("endpilot.transport.raknet.connect", side_effect=AssertionError("called RakNet dial")) as raknet,
                    patch("endpilot.transport.nethernet.connect", side_effect=AssertionError("called NetherNet dial")) as nethernet,
                    patch("endpilot.transport.raknet.advertised_protocol", side_effect=AssertionError("called RakNet discovery")) as ping,
                ):
                    await bot.join_transport(wire, server_address=self.address, chunk_radius=3, timeline=timeline,
                                             on_world_start=worlds.append)
                raknet.assert_not_awaited()
                nethernet.assert_not_awaited()
                ping.assert_not_awaited()
                request, login = wire.sent[:2]
                self.assertIsInstance(request, b.RequestNetworkSettingsPacket)
                self.assertIsInstance(login, b.LoginPacket)
                self.assertEqual((request.client_network_version, login.client_network_version), (number, number))
                auth, client = self.login_claims(login)
                self.assertEqual(auth["AuthenticationType"], 2)
                self.assertEqual(_jwt_claims(auth["Token"].encode())["xname"], "RelayPlayer")
                self.assertEqual((client["ServerAddress"], client["ThirdPartyName"]), (self.address, "RelayPlayer"))
                if configured is None:
                    self.assertIsNot(bot.protocol, previous)
                else:
                    self.assertIs(bot.protocol, previous)
                self.assertEqual(spawns, [("initial", bot.protocol, bot.protocol)])
                self.assertIs(bot.packets.transport, wire)
                self.assertEqual(len(worlds), 1)
                self.assertEqual(next(p.chunk_radius for p in wire.sent if isinstance(p, b.RequestChunkRadiusPacket)), 3)
                self.assertEqual(timeline.sent_count("LoginPacket"), 1)
                await bot.swing()
                self.assertIsInstance(wire.sent[-1], b.AnimatePacket)
                await bot.close()
                wire.close.assert_awaited_once()

    async def test_busy_invalid_and_unstarted_joins_keep_caller_ownership(self):
        active = self.wire()
        unused = self.wire()
        unstarted = self.bot.join_transport(unused, server_address=self.address)
        unstarted.close()
        await self.bot.join_transport(active, server_address=self.address)
        with self.assertRaisesRegex(RuntimeError, "already connecting or connected"):
            await self.bot.join_transport(unused, server_address=self.address)
        self.assertIs(self.bot.packets.transport, active)
        await self.bot.close()
        active.close.assert_awaited_once()
        for options, error in (({"server_address": ""}, ValueError), ({"server_address": 12}, TypeError),
                               ({"chunk_radius": 0}, ValueError), ({"locale": "bad"}, ValueError),
                               ({"timeout": "bad"}, TypeError)):
            with self.subTest(options=options), self.assertRaises(error):
                await self.bot.join_transport(unused, **{"server_address": self.address, **options})
        self.assertEqual(unused.sent, [])
        unused.close.assert_not_awaited()
        await unused.close()

    async def test_repeated_join_cancellation_drains_one_close_during_credentials(self):
        wire = self.wire()
        entered, closing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def acquire(_provider):
            entered.set()
            await asyncio.Future()

        async def close():
            closing.set()
            await finish.wait()

        wire.close.side_effect = close
        with patch("endpilot.bot.acquire_online_identity", side_effect=acquire):
            running = asyncio.create_task(self.bot.join_transport(wire, server_address=self.address,
                                                                  credential_provider=object()))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                running.cancel("first cancellation")
                await asyncio.wait_for(closing.wait(), 1)
                running.cancel("second cancellation")
                await asyncio.sleep(0)
                self.assertFalse(running.done())
                self.assertEqual(wire.sent, [])
                wire.close.assert_awaited_once()
                finish.set()
                with self.assertRaisesRegex(asyncio.CancelledError, "first cancellation"):
                    await asyncio.wait_for(running, 1)
            finally:
                finish.set()
                await asyncio.gather(running, return_exceptions=True)
        replacement = self.wire()
        await self.bot.join_transport(replacement, server_address=self.address)
        self.assertIs(self.bot.packets.transport, replacement)
        wire.close.assert_awaited_once()

    async def test_close_before_child_runs_or_while_provider_waits_closes_once(self):
        for before_provider in (True, False):
            with self.subTest(before_provider=before_provider):
                wire = self.wire()
                entered = asyncio.Event()

                async def acquire(_provider):
                    entered.set()
                    await asyncio.Future()

                with patch("endpilot.bot.acquire_online_identity", side_effect=acquire) as authorize:
                    running = asyncio.create_task(self.bot.join_transport(wire, server_address=self.address,
                                                                         credential_provider=object()))
                    if not before_provider:
                        await asyncio.wait_for(entered.wait(), 1)
                    await asyncio.create_task(self.bot.close())
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(running, 1)
                    self.assertEqual(authorize.await_count, 0 if before_provider else 1)
                self.assertEqual(wire.sent, [])
                wire.close.assert_awaited_once()
                self.assertTrue(wire.closed)

    async def test_concurrent_close_during_credentials_drains_once_despite_caller_cancel(self):
        wire, replacement = self.wire(), self.wire()
        authorized, entered, release, released = (asyncio.Event() for _ in range(4))

        async def acquire(_provider):
            authorized.set()
            await asyncio.Future()

        async def close_link():
            entered.set()
            await release.wait()
            released.set()

        wire.close.side_effect = close_link
        closing = []
        with patch("endpilot.bot.acquire_online_identity", side_effect=acquire):
            joining = asyncio.create_task(self.bot.join_transport(wire, server_address=self.address,
                                                                  credential_provider=object()))
            try:
                await asyncio.wait_for(authorized.wait(), 1)
                first = asyncio.create_task(self.bot.close())
                closing.append(first)
                await asyncio.wait_for(entered.wait(), 1)
                second = asyncio.create_task(self.bot.close())
                closing.append(second)
                await asyncio.sleep(0)
                second_waited = not second.done()
                first.cancel("first close caller cancelled")
                await asyncio.sleep(0)
                first_waited = not first.done()
                first.cancel("repeated close caller cancellation")
                third = asyncio.create_task(self.bot.close())
                closing.append(third)
                await asyncio.sleep(0)
                third_waited = not third.done()
                await self.bot.join_transport(replacement, server_address=self.address)
                self.assertFalse(released.is_set())
                self.assertEqual(wire.sent, [])
                self.assertIs(self.bot.packets.transport, replacement)
                release.set()
                await asyncio.wait_for(asyncio.gather(second, third), 1)
                with self.assertRaisesRegex(asyncio.CancelledError, "first close caller cancelled"):
                    await asyncio.wait_for(first, 1)
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(joining, 1)
                self.assertTrue(released.is_set())
                self.assertTrue(second_waited and first_waited and third_waited)
                wire.close.assert_awaited_once()
                replacement.close.assert_not_awaited()
                self.assertIs(self.bot.packets.transport, replacement)
            finally:
                release.set()
                await asyncio.gather(joining, *closing, return_exceptions=True)

    async def test_concurrent_closes_share_the_published_transport_failure(self):
        wire = self.wire()
        entered, release = asyncio.Event(), asyncio.Event()
        failure = OSError("supplied link close failed")

        async def close_link():
            entered.set()
            await release.wait()
            raise failure

        wire.close.side_effect = close_link
        await self.bot.join_transport(wire, server_address=self.address)
        first = asyncio.create_task(self.bot.close())
        second = None
        try:
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(self.bot.close())
            await asyncio.sleep(0)
            self.assertFalse(second.done())
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 1)
            self.assertEqual(results, [failure, failure])
            wire.close.assert_awaited_once()
        finally:
            release.set()
            if second is not None:
                await asyncio.gather(second, return_exceptions=True)
            await asyncio.gather(first, return_exceptions=True)

    async def test_provider_can_close_its_supplied_transport_without_waiting_on_itself(self):
        wire = self.wire()

        async def authorize(_provider):
            await self.bot.close()
            self.assertTrue(wire.closed)
            return _online_identity()

        with patch("endpilot.bot.acquire_online_identity", side_effect=authorize):
            with self.assertRaisesRegex(ConnectionError, "player closed while joining"):
                await asyncio.wait_for(self.bot.join_transport(wire, server_address=self.address,
                                                                credential_provider=object()), 1)
        wire.close.assert_awaited_once()
        self.assertEqual(wire.sent, [])

    async def assert_close_tasks_finish(self, *tasks):
        _, pending = await asyncio.wait(tasks, timeout=2)
        if pending:
            # Unblock the old circular waiter so this regression fails without hanging the runner.
            supplied = self.bot._supplied_close
            if supplied is not None and supplied.completion is not None and not supplied.completion.done():
                supplied.completion.set_result(None)
            await asyncio.gather(*tasks, return_exceptions=True)
            self.fail("reentrant close did not finish naturally")

    async def test_cancelled_provider_finally_can_reenter_supplied_close(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                wire, replacement = self.wire(), self.wire()
                entered, in_finally, release_finally = (asyncio.Event() for _ in range(3))

                async def provider(_public_key):
                    entered.set()
                    try:
                        await asyncio.Future()
                    finally:
                        in_finally.set()
                        await release_finally.wait()
                        await self.bot.close()

                joining = asyncio.create_task(self.bot.join_transport(
                    wire, server_address=self.address, credential_provider=provider,
                ))
                closing = []
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    external = asyncio.create_task(self.bot.close())
                    closing.append(external)
                    await asyncio.wait_for(in_finally.wait(), 1)
                    waiter = asyncio.create_task(self.bot.close())
                    closing.append(waiter)
                    await asyncio.sleep(0)
                    self.assertFalse(waiter.done())
                    if replace:
                        await self.bot.join_transport(replacement, server_address=self.address)
                    release_finally.set()
                    await self.assert_close_tasks_finish(joining, external, waiter)
                    await external
                    await waiter
                    with self.assertRaises(asyncio.CancelledError):
                        await joining
                finally:
                    release_finally.set()
                    if not closing:
                        joining.cancel()
                    await asyncio.gather(joining, *closing, return_exceptions=True)
                self.assertEqual(wire.sent, [])
                wire.close.assert_awaited_once()
                self.assertTrue(wire.closed)
                if replace:
                    self.assertIs(self.bot.packets.transport, replacement)
                    replacement.close.assert_not_awaited()
                    await self.bot.close()

    async def test_supplied_transport_close_can_reenter_bot_close(self):
        wire = self.wire()

        async def close_link():
            await self.bot.close()
            await Wire.close(wire)

        wire.close.side_effect = close_link
        await self.bot.join_transport(wire, server_address=self.address)
        closing = asyncio.create_task(self.bot.close())
        await self.assert_close_tasks_finish(closing)
        await closing
        self.assertTrue(wire.closed)
        wire.close.assert_awaited_once()

    async def test_supplied_reader_can_reenter_close_while_cancelling(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                wire = self.wire()
                entered, unwinding, allow_return, returned, physical_closed = (asyncio.Event() for _ in range(5))

                async def receive():
                    entered.set()
                    try:
                        return await Wire.recv(wire)
                    finally:
                        unwinding.set()
                        await allow_return.wait()
                        await asyncio.shield(self.bot.close())
                        returned.set()

                async def close_link():
                    await Wire.close(wire)
                    physical_closed.set()

                await self.bot.join_transport(wire, server_address=self.address)
                wire.recv = receive
                wire.close.side_effect = close_link
                await asyncio.wait_for(entered.wait(), 1)
                closing = asyncio.create_task(self.bot.close())
                try:
                    await asyncio.wait_for(unwinding.wait(), 1)
                    await asyncio.wait_for(physical_closed.wait(), 1)
                    self.assertFalse(closing.done())
                    if replace:
                        replacement = self.wire()
                        await self.bot.join_transport(replacement, server_address=self.address)
                    allow_return.set()
                    await closing
                    self.assertTrue(returned.is_set() and wire.closed)
                    wire.close.assert_awaited_once()
                    if replace:
                        self.assertIs(self.bot.packets.transport, replacement)
                        await self.bot.swing()
                        replacement.close.assert_not_awaited()
                        await self.bot.close()
                finally:
                    allow_return.set()
                    await asyncio.gather(closing, return_exceptions=True)

    async def test_supplied_reader_finishes_after_requesting_close(self):
        for shielded in (False, True):
            for outcome in ("frame", "empty_batch", "receive_error", "close_error"):
                with self.subTest(shielded=shielded, outcome=outcome):
                    wire = self.wire()
                    b = wire.protocol.binding
                    read_error = ConnectionResetError("receive failed")
                    close_error = OSError("physical close failed")
                    requested, allow_close = asyncio.Event(), asyncio.Event()

                    async def receive():
                        data = await Wire.recv(wire)
                        if shielded:
                            await asyncio.shield(self.bot.close())
                        else:
                            await self.bot.close()
                        requested.set()
                        if outcome == "receive_error":
                            raise read_error
                        return data

                    async def close_link():
                        await allow_close.wait()
                        await Wire.close(wire)
                        if outcome == "close_error":
                            raise close_error

                    await self.bot.join_transport(wire, server_address=self.address)
                    seen = []
                    packets = self.bot.packets
                    packets.subscribe_raw(lambda raw: seen.append(packets.protocol.decode(raw).time)
                                          if raw.packet_id == b.SetTimePacket.ID else None)
                    wire.recv = AsyncMock(side_effect=receive)
                    wire.close.side_effect = close_link
                    if outcome == "empty_batch":
                        wire.incoming.put_nowait(b"")
                    else:
                        wire.push(b.SetTimePacket(time=31))
                    try:
                        await asyncio.wait_for(requested.wait(), 1)
                        closing = asyncio.create_task(self.bot.close())
                        await asyncio.sleep(0)
                        self.assertFalse(closing.done())
                    finally:
                        allow_close.set()

                    failure = {"receive_error": read_error, "close_error": close_error}.get(outcome)
                    if failure is None:
                        await closing
                    else:
                        with self.assertRaises(type(failure)) as raised:
                            await closing
                        self.assertIs(raised.exception, failure)
                    self.assertEqual(seen, [31] if outcome in ("frame", "close_error") else [])
                    self.assertEqual(self.bot.session_end.kind, "local_close")
                    wire.recv.assert_awaited_once()
                    wire.close.assert_awaited_once()
                    self.assertTrue(wire.closed)

    async def test_supplied_close_unblocks_a_send_holding_the_movement_lock(self):
        for reenter in (False, True):
            with self.subTest(reenter=reenter):
                wire = self.wire()
                b = wire.protocol.binding
                wire.push(b.MovePlayerPacket(
                    player_id=13, pos=b.Vec3(x=0.5, y=101.62, z=0.5), rot=b.Vec2(x=0, y=0),
                    reset_position=2, y_head_rot=0, on_ground=True, riding_id=0, tick=0, teleport_data=None,
                ))
                await self.bot.join_transport(wire, server_address=self.address)
                await asyncio.wait_for(self.bot.wait_for_position_sync(), 1)
                packets = self.bot.packets
                entered, callback_returned, closing_link, allow_close, physical_closed, allow_send = (
                    asyncio.Event() for _ in range(6)
                )

                async def before_send():
                    entered.set()
                    if reenter:
                        await asyncio.shield(self.bot.close())
                        callback_returned.set()
                    await physical_closed.wait()
                    await allow_send.wait()
                    raise ConnectionError("link closed before sending")

                async def close_link():
                    closing_link.set()
                    await allow_close.wait()
                    await Wire.close(wire)
                    physical_closed.set()

                wire.before_send = before_send
                wire.close.side_effect = close_link
                sent = len(wire.sent)
                swinging = asyncio.create_task(self.bot.missed_swing())
                external = None
                try:
                    await asyncio.wait_for(entered.wait(), 1)
                    if reenter:
                        await asyncio.wait_for(callback_returned.wait(), 1)
                    external = asyncio.create_task(self.bot.close())
                    await asyncio.wait_for(closing_link.wait(), 1)
                    self.assertFalse(external.done() or swinging.done())
                    with self.assertRaisesRegex(ConnectionError, "packet stream closed"):
                        await packets.send(b.AnimatePacket())
                    allow_close.set()
                    await asyncio.wait_for(physical_closed.wait(), 1)
                    self.assertFalse(external.done() or swinging.done())
                    allow_send.set()
                    with self.assertRaisesRegex(ConnectionError, "link closed before sending"):
                        await swinging
                    await external
                    self.assertTrue(wire.closed)
                    self.assertEqual(len(wire.sent), sent)
                    wire.close.assert_awaited_once()
                finally:
                    allow_close.set()
                    physical_closed.set()
                    allow_send.set()
                    await asyncio.gather(swinging, return_exceptions=True)
                    if external is not None:
                        await asyncio.gather(external, return_exceptions=True)

    async def test_inherited_callback_scope_expires_but_keeps_its_generation(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                wire = self.wire()
                start_close, physical_entered, allow_close = (asyncio.Event() for _ in range(3))

                async def close_later():
                    await start_close.wait()
                    await self.bot.close()

                async def close_link():
                    physical_entered.set()
                    await allow_close.wait()
                    await Wire.close(wire)

                async def before_send():
                    nonlocal child
                    child = asyncio.create_task(close_later())

                child = None
                await self.bot.join_transport(wire, server_address=self.address)
                wire.before_send = before_send
                wire.close.side_effect = close_link
                await self.bot.swing()
                self.assertIsNotNone(child)
                external = asyncio.create_task(self.bot.close())
                try:
                    await asyncio.wait_for(physical_entered.wait(), 1)
                    if replace:
                        replacement = self.wire()
                        await self.bot.join_transport(replacement, server_address=self.address)
                    start_close.set()
                    await asyncio.sleep(0)
                    if replace:
                        await asyncio.wait_for(child, 1)
                        self.assertIs(self.bot.packets.transport, replacement)
                        replacement.close.assert_not_awaited()
                    else:
                        self.assertFalse(child.done())
                    allow_close.set()
                    await external
                    await child
                    self.assertTrue(wire.closed)
                    wire.close.assert_awaited_once()
                    if replace:
                        await self.bot.close()
                finally:
                    start_close.set()
                    allow_close.set()
                    await asyncio.gather(external, child, return_exceptions=True)

    async def test_provider_failure_preserves_the_error_and_cleans_up_before_any_send(self):
        wire = self.wire()
        wire.close.side_effect = OSError("local cleanup failed")
        failure = ValueError("provider failed before the handshake")
        with patch("endpilot.bot.acquire_online_identity", side_effect=failure):
            with self.assertRaises(ValueError) as error:
                await self.bot.join_transport(wire, server_address=self.address, credential_provider=object())
        self.assertIs(error.exception, failure)
        self.assertIn("local cleanup failed", " ".join(failure.__notes__))
        self.assertEqual(wire.sent, [])
        wire.close.assert_awaited_once()
        self.assertIsNone(self.bot.session_end)
        await self.bot.join_transport(self.wire(), server_address=self.address)

    async def test_timeout_or_rejection_during_handshake_closes_the_supplied_link(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                wire = self.wire(settings=refused, spawn=False)
                b = wire.protocol.binding
                if refused:
                    wire.push(b.DisconnectPacket(reason=b.DisconnectFailReason.KICKED))
                with self.assertRaises(LoginRefused if refused else TimeoutError):
                    await self.bot.join_transport(wire, server_address=self.address, timeout=0.2)
                self.assertIsInstance(wire.sent[0], b.RequestNetworkSettingsPacket)
                self.assertEqual(len(wire.sent), 2 if refused else 1)
                wire.close.assert_awaited_once()
                self.assertTrue(wire.closed)
                self.assertIsNone(self.bot.session_end)
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = self.bot.packets

    async def test_close_during_failed_supplied_handshake_drains_the_link(self):
        wire = self.wire(settings=False, spawn=False)
        failure = OSError("receive failed after the first send")
        wire.incoming.put_nowait(failure)
        entered, release = asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await release.wait()
            await self.bot.close()
            await Wire.close(wire)

        wire.close.side_effect = close
        joining = asyncio.create_task(self.bot.join_transport(wire, server_address=self.address))
        closing = None
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertEqual(len(wire.sent), 1)
            closing = asyncio.create_task(self.bot.close())
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            self.assertFalse(joining.done())
            release.set()
            await self.assert_close_tasks_finish(closing, joining)
            await closing
            with self.assertRaises(OSError) as error:
                await joining
            self.assertIs(error.exception, failure)
            self.assertTrue(wire.closed)
            wire.close.assert_awaited_once()
        finally:
            release.set()
            if closing is not None:
                await asyncio.gather(closing, return_exceptions=True)
            await asyncio.gather(joining, return_exceptions=True)

    async def test_failed_supplied_join_keeps_the_last_automatic_protocol_and_retries_with_default(self):
        bot = Bot(protocol=None)
        self.addAsyncCleanup(bot.close)
        old = self.wire(2193)
        with (
            patch("endpilot.transport.raknet.advertised_protocol", return_value=2193),
            patch("endpilot.transport.raknet.connect", return_value=old),
        ):
            await bot.join_raknet("127.0.0.1")
        prior = bot.protocol
        self.assertEqual(prior.number, 2193)
        await bot.close()
        refused = self.wire(spawn=False)
        b = refused.protocol.binding
        refused.push(b.DisconnectPacket(reason=b.DisconnectFailReason.KICKED))
        with self.assertRaises(LoginRefused):
            await bot.join_transport(refused, server_address=self.address)
        self.assertIs(bot.protocol, prior)
        self.assertEqual([packet.client_network_version for packet in refused.sent], [2225, 2225])
        refused.close.assert_awaited_once()

        retry = self.wire()
        await bot.join_transport(retry, server_address=self.address)
        self.assertEqual(bot.protocol.number, 2225)
        self.assertIs(bot.protocol, bot.packets.protocol)

    async def test_supplied_transport_can_rejoin_while_the_old_provider_drains(self):
        first, replacement = self.wire(), self.wire()
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def acquire(_provider):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                return _online_identity()

        with patch("endpilot.bot.acquire_online_identity", side_effect=acquire):
            joining = asyncio.create_task(self.bot.join_transport(first, server_address=self.address,
                                                                  credential_provider=object()))
            closing = None
            try:
                await asyncio.wait_for(entered.wait(), 1)
                with self.assertRaisesRegex(RuntimeError, "already connecting or connected"):
                    await self.bot.join_transport(replacement, server_address=self.address)
                replacement.close.assert_not_awaited()
                closing = asyncio.create_task(self.bot.close())
                await asyncio.wait_for(cancelled.wait(), 1)
                await self.bot.join_transport(replacement, server_address=self.address)
                self.assertFalse(closing.done())
                release.set()
                await asyncio.wait_for(closing, 1)
                with self.assertRaisesRegex(ConnectionError, "player closed while joining"):
                    await asyncio.wait_for(joining, 1)
            finally:
                release.set()
                if closing is not None:
                    await asyncio.gather(closing, return_exceptions=True)
                joining.cancel()
                await asyncio.gather(joining, return_exceptions=True)
        self.assertEqual(first.sent, [])
        first.close.assert_awaited_once()
        replacement.close.assert_not_awaited()
        self.assertIs(self.bot.packets.transport, replacement)

    async def test_online_credentials_precede_the_network_timeout_and_forward_encryption(self):
        identity = _online_identity()
        wire = self.wire(spawn=False)
        b = wire.protocol.binding
        salt = b"supplied game relay"
        key = ec.generate_private_key(ec.SECP384R1())
        expected_key = hashlib.sha256(salt + key.exchange(ec.ECDH(), identity.key.public_key())).digest()
        token = ec_token(key, {"salt": base64.b64encode(salt).decode()})
        wire.enable_encryption = Mock()
        wire.push(b.ServerToClientHandshakePacket(token=token))
        wire.push(b.StartGamePacket(runtime_id=13, entity_id=27))
        wire.push(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
        provider = object()

        async def authorize(_provider):
            await asyncio.sleep(0.35)
            self.assertEqual(wire.sent, [])
            return identity

        with patch("endpilot.bot.acquire_online_identity", side_effect=authorize) as acquire:
            await self.bot.join_transport(wire, server_address=self.address, credential_provider=provider, timeout=0.2)
        acquire.assert_awaited_once_with(provider)
        self.assertIs(self.bot.identity, identity)
        auth, client = self.login_claims(wire.sent[1])
        self.assertEqual((auth["AuthenticationType"], client["ThirdPartyName"], client["ServerAddress"]),
                         (0, identity.name, self.address))
        self.assertIsInstance(wire.sent[2], b.ClientToServerHandshakePacket)
        wire.enable_encryption.assert_called_once_with(expected_key)


class SessionExpressionTests(unittest.IsolatedAsyncioTestCase):
    async def _connect(self, version):
        protocol = Protocol(version)
        b = protocol.binding
        wire = Wire(protocol)
        bot = Bot("Expression", protocol=version)
        timeline = PacketTimeline()
        self.addAsyncCleanup(bot.close)
        for packet in (
            b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
            b.StartGamePacket(runtime_id=13, entity_id=27),
            b.PlayStatusPacket(status=3),
        ):
            wire.push(packet)
        with patch("endpilot.transport.nethernet.connect", new=AsyncMock(return_value=wire)):
            await bot.join_nethernet("http://127.0.0.1:20232", timeline=timeline)
        return bot, wire, timeline

    async def test_expression_actions_encode_and_use_the_logged_in_player(self):
        bot, wire, timeline = await self._connect(2225)
        b = wire.protocol.binding
        own_uuid = bot.identity.uuid
        bot.identity.uuid = uuid4()
        beginning = len(wire.sent)
        self.assertIsNone(await bot.animate("WAKE_UP", 1.25))
        self.assertIsNone(await bot.swing("MINE"))
        for quiet in (False, True):
            self.assertIsNone(await bot.emote("4c8ae710-df2e-47cd-814d-cc7bf21a3d67", quiet))
        self.assertIsNone(await bot.change_skin("fixture-color", [7, 13, 23, 255]))

        alert, swing, speaking, muted, skin = wire.sent[beginning:]
        self.assertEqual((alert.action, alert.data, alert.runtime_id), (b.AnimatePacket.Action.WAKE_UP, 1.25, 13))
        self.assertEqual((swing.action, swing.swing_source, swing.hand_slot),
                         (b.AnimatePacket.Action.SWING, b.ActorSwingSource.MINE, b.HandSlot.MAINHAND))
        self.assertEqual((speaking.runtime_id, muted.runtime_id), (13, 13))
        self.assertEqual((speaking.flags, muted.flags), (0, 2))
        self.assertEqual(skin.uuid, own_uuid)
        self.assertEqual((skin.skin.skin_image.width, skin.skin.skin_image.height), (64, 32))
        self.assertEqual(skin.skin.skin_image.image_bytes, b"\x07\x0d\x17\xff" * (64 * 32))

        since = timeline.next_index
        received = asyncio.create_task(bot.packets.wait_for_packet(b.PlayerSkinPacket.ID, timeout=1))
        await asyncio.sleep(0)
        wire.push(skin)
        await received
        observed, = timeline.received("PlayerSkinPacket", since=since)
        decoded = bot.protocol.decode(observed.raw)
        self.assertEqual(decoded.skin.skin_image.image_bytes, skin.skin.skin_image.image_bytes)

        before_invalid = len(wire.sent)
        with self.assertRaises(EncodeError):
            await bot.animate("ROW_RIGHT")
        self.assertEqual(len(wire.sent), before_invalid)

    async def test_skin_defaults_to_opaque_black_and_rejects_invalid_colors(self):
        black = b"\0\0\0\xff"
        color = b"\x07\x0d\x17\xff"
        for version in (2193, 2225):
            with self.subTest(protocol=version):
                bot, wire, _ = await self._connect(version)
                before = len(wire.sent)
                self.assertIsNone(await bot.change_skin("default"))
                self.assertIsNone(await bot.change_skin("color", list(color)))
                packets = wire.sent[before:]
                self.assertEqual([packet.skin.id for packet in packets], ["default", "color"])
                for packet, pixel in zip(packets, (black, color), strict=True):
                    image = packet.skin.skin_image
                    self.assertEqual((image.width, image.height), (64, 32))
                    self.assertEqual(image.image_bytes, pixel * (64 * 32))
                with self.assertRaises(ValueError):
                    await bot.change_skin("wrong-length", [1, 2, 3])
                with self.assertRaises(ValueError):
                    await bot.change_skin("empty", [])
                self.assertEqual(len(wire.sent), before + 2)

    async def test_explicit_swing_hand_preserves_default_bytes_and_positional_source(self):
        bot, wire, _ = await self._connect(2225)
        binding = bot.protocol.binding
        beginning = len(wire.sent)
        self.assertIsNone(await bot.swing())
        self.assertIsNone(await bot.swing(hand="mainhand"))
        self.assertIsNone(await bot.swing("NONE", hand="offhand"))
        self.assertIsNone(await bot.swing("MINE", hand="offhand"))
        default, main, off, mine = wire.sent[beginning:]
        default, main, off = map(bot.protocol.encode, (default, main, off))
        self.assertEqual(default, main)
        self.assertEqual((off.header, off.body), (main.header, main.body[:-1] + b"\x01"))
        self.assertEqual(main.body[-1], 0)
        self.assertEqual((mine.action, mine.runtime_id, mine.swing_source, mine.hand_slot),
                         (binding.AnimatePacket.Action.SWING, 13, binding.ActorSwingSource.MINE,
                          binding.HandSlot.OFFHAND))

    async def test_swing_hand_rejections_are_local_and_legacy_mainhand_is_unchanged(self):
        for version in (2193, 2225):
            with self.subTest(protocol=version):
                bot, wire, _ = await self._connect(version)
                binding = bot.protocol.binding
                beginning = len(wire.sent)
                if version == 2193:
                    self.assertIsNone(await bot.swing())
                    self.assertIsNone(await bot.swing(hand="mainhand"))
                    default, main = wire.sent[beginning:]
                    expected = binding.AnimatePacket(action=binding.AnimatePacket.Action.SWING, runtime_id=13,
                                                     swing_source=binding.ActorSwingSource.NONE)
                    self.assertFalse(hasattr(main, "hand_slot"))
                    self.assertEqual(bot.protocol.encode(default), bot.protocol.encode(expected))
                    self.assertEqual(bot.protocol.encode(main), bot.protocol.encode(expected))
                    beginning += 2
                    with self.assertRaisesRegex(ValueError, "offhand.*protocol"):
                        await bot.swing(hand="offhand")
                for hand in (None, True, "OFFHAND", "other"):
                    with self.subTest(hand=hand), self.assertRaisesRegex(ValueError, "hand must be"):
                        await bot.swing(hand=hand)
                with self.assertRaises(TypeError):
                    await bot.swing("NONE", "mainhand")
                with self.assertRaises(KeyError):
                    await bot.swing("not-a-source")
                self.assertEqual(len(wire.sent), beginning)

    async def test_synchronized_position_and_predicted_feet_height(self):
        bot, wire, _ = await self._connect(2225)
        b = wire.protocol.binding
        wire.push(b.MovePlayerPacket(player_id=13, pos=b.Vec3(x=12.5, y=-58.38, z=-3.5)))

        x, y, z = await bot.wait_for_position_sync(timeout=1)
        self.assertEqual((x, z), (12.5, -3.5))
        self.assertAlmostEqual(y, -58.38, places=4)
        x, y, z = bot.movement_state.feet_position
        self.assertEqual((x, z), (12.5, -3.5))
        self.assertAlmostEqual(y, -60, places=4)

    async def test_position_sync_times_out_without_a_position_packet(self):
        bot, _, _ = await self._connect(2225)
        with self.assertRaises(TimeoutError):
            await bot.wait_for_position_sync(timeout=0)

    async def test_missed_swing_returns_the_submitted_input_tick(self):
        bot, wire, _ = await self._connect(2225)
        b = wire.protocol.binding
        wire.push(b.MovePlayerPacket(player_id=13, pos=b.Vec3(x=12.5, y=81.62, z=-3.5)))
        await bot.wait_for_position_sync(timeout=1)
        start = len(wire.sent)

        tick = await bot.missed_swing()

        animation, frame = wire.sent[start:]
        self.assertEqual((animation.runtime_id, animation.swing_source), (13, b.ActorSwingSource.ATTACK))
        self.assertIn(b.PlayerAuthInputPacket.InputData.MISSED_SWING, frame.input_data)
        self.assertEqual(tick, frame.client_tick)


class SessionTerrainTests(unittest.IsolatedAsyncioTestCase):
    def _terrain_fixture(self, dimension_id):
        protocol = Protocol(2225)
        transport = SimpleNamespace(send=AsyncMock())
        packets = PacketConnection(transport, protocol, SimpleNamespace(compression_algorithm=65535, compression_threshold=0))
        blocks = Blocks(packets, None, None, dimension_id=dimension_id)
        blocks.start()
        self.addCleanup(blocks.close)
        terrain = _TerrainObserver(blocks)
        self.addAsyncCleanup(terrain.close)

        def deliver(packet):
            packets._notify(packets._subscribers, protocol.encode(packet))

        return protocol, transport, blocks, deliver

    async def test_login_dimension_change_keeps_global_metadata_and_current_terrain(self):
        protocol = Protocol(2225)
        b = protocol.binding
        wire = Wire(protocol)
        bot = Bot("LoginTerrain", protocol=2225)
        timeline = PacketTimeline()
        self.addAsyncCleanup(bot.close)
        requests = asyncio.Queue()

        async def send(batch):
            for raw in read_batch(batch):
                if raw.packet_id == b.SubChunkRequestPacket.ID:
                    requests.put_nowait(protocol.decode(raw))

        wire.send = send
        for packet in (
            b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
            b.StartGamePacket(runtime_id=4, entity_id=17),
            b.DimensionDataPacket(dimension_definitions={
                "test:height": b.DimensionDataPacket.DimensionDefinition(dimension_type=1, min_y=32, height_range=64),
            }),
            b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=0, y=0, z=0), radius=0),
            b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), dimension_id=0, client_request_sub_chunk_limit=2),
            b.ChangeDimensionPacket(dimension_id=1),
            b.LevelChunkPacket(pos=b.ChunkPos(x=2, z=0), dimension_id=1, client_request_sub_chunk_limit=2),
            b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
        ):
            wire.push(packet)

        with patch("endpilot.transport.nethernet.connect", return_value=wire):
            await bot.join_nethernet(
                "http://127.0.0.1:20232", timeline=timeline, retain_initial_chunks=True, load_announced_terrain=True,
            )
        request = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual((request.dimension_type, request.center_pos.x, request.center_pos.z), (1, 2, 0))
        self.assertEqual([offset.y for offset in request.sub_chunk_pos_offsets], [2, 3])
        await asyncio.sleep(0)
        self.assertTrue(requests.empty())
        columns = timeline.received("LevelChunkPacket")
        self.assertEqual([protocol.decode(column.raw).dimension_id for column in columns], [0, 1])

    async def test_column_loads_once_and_concurrent_unknown_queries_send_nothing(self):
        protocol, transport, blocks, deliver = self._terrain_fixture(dimension_id=3)
        b = protocol.binding
        deliver(b.DimensionDataPacket(dimension_definitions={
            "test:height": b.DimensionDataPacket.DimensionDefinition(dimension_type=3, min_y=-32, height_range=64),
        }))
        column = b.LevelChunkPacket(
            pos=b.ChunkPos(x=0, z=-1), dimension_id=3, client_request_sub_chunk_limit=2,
        )
        deliver(column)
        deliver(column)
        await asyncio.sleep(0)
        sent, = transport.send.await_args_list
        request = protocol.decode(next(read_batch(sent.args[0])))
        self.assertIsInstance(request, b.SubChunkRequestPacket)
        self.assertEqual(request.dimension_type, 3)
        self.assertEqual((request.center_pos.x, request.center_pos.y, request.center_pos.z), (0, 0, -1))
        self.assertEqual([offset.y for offset in request.sub_chunk_pos_offsets], [-2, -1])

        async def read(pos):
            return blocks.observed_block(pos)

        unknown = await asyncio.gather(read((12, -31, -4)), read((13, -30, -6)))
        self.assertEqual(unknown, [None, None])
        transport.send.assert_awaited_once()

        deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=12, y=-31, z=-4), layer=1, runtime_id=42))
        deliver(column)
        await asyncio.sleep(0)
        self.assertIsNone(blocks.observed_block((12, -31, -4)))
        self.assertEqual(blocks.observed_block((12, -31, -4), layer=1).runtime_id, 42)
        transport.send.assert_awaited_once()

        deliver(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=0), dimension_id=3, sub_chunks_count=1,
                                   serialized_chunk=b"\x09\x01\xfe\x01\x54"))
        self.assertEqual(blocks.observed_block((17, -32, 3)).runtime_id, 42)
        transport.send.assert_awaited_once()

        # Switch dimensions before the queued request for a second old column sends.
        deliver(b.LevelChunkPacket(pos=b.ChunkPos(x=1, z=-1), dimension_id=3,
                                   client_request_sub_chunk_limit=2))
        deliver(b.ChangeDimensionPacket(dimension_id=1))
        deliver(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=-1), dimension_id=1,
                                   client_request_sub_chunk_limit=-1))
        await asyncio.sleep(0)
        self.assertEqual(transport.send.await_count, 2)
        new_request = protocol.decode(next(read_batch(transport.send.await_args.args[0])))
        self.assertEqual(new_request.dimension_type, 1)
        self.assertEqual([offset.y for offset in new_request.sub_chunk_pos_offsets], list(range(8)))
        self.assertIsNone(blocks.observed_block((12, -31, -4), layer=1))

    async def test_published_column_reloads_on_return_and_only_adds_new_sections(self):
        protocol, transport, blocks, deliver = self._terrain_fixture(dimension_id=0)
        b = protocol.binding
        pos = (6, -63, 5)

        def publish(x, z):
            deliver(b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=x, y=0, z=z), radius=64))

        def announce(limit):
            deliver(b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), dimension_id=0,
                                       client_request_sub_chunk_limit=limit))

        def receive_section(runtime_id):
            entry = b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=b.SubChunkPacket.SubChunkPosOffset(x=0, y=-4, z=0),
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
                serialized_sub_chunk=bytes((9, 1, 252, 1, runtime_id * 2)),
            )
            deliver(b.SubChunkPacket(dimension_type=0, center_pos=b.SubChunkPos(x=0, y=0, z=0),
                                     sub_chunk_data=[entry]))

        def offsets():
            requests = [protocol.decode(next(read_batch(call.args[0]))) for call in transport.send.await_args_list]
            return [[offset.y for offset in request.sub_chunk_pos_offsets] for request in requests]

        publish(0, 0)
        announce(1)
        await asyncio.sleep(0)
        self.assertEqual(offsets(), [[-4]])
        receive_section(42)
        deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=-63, z=5), layer=1, runtime_id=43))
        self.assertEqual(blocks.observed_block(pos).runtime_id, 42)
        self.assertEqual(blocks.observed_block(pos, layer=1).runtime_id, 43)

        announce(1)
        announce(3)
        await asyncio.sleep(0)
        self.assertEqual(offsets(), [[-4], [-3, -2]])
        self.assertEqual(blocks.observed_block(pos).runtime_id, 42)

        announce(4)  # Queue the fourth section while the column is still published.
        publish(1000, 1000)
        self.assertIsNone(blocks.observed_block(pos))
        self.assertIsNone(blocks.observed_block(pos, layer=1))
        receive_section(51)
        deliver(b.UpdateBlockPacket(pos=b.BlockPos(x=6, y=-63, z=5), runtime_id=52))
        announce(3)
        publish(0, 0)
        self.assertIsNone(blocks.observed_block(pos))

        announce(1)
        await asyncio.sleep(0)
        self.assertEqual(offsets(), [[-4], [-3, -2], [-4]])
        receive_section(53)
        self.assertEqual(blocks.observed_block(pos).runtime_id, 53)
        layer = blocks.observed_block(pos, layer=1)
        self.assertTrue(layer.is_air)
        self.assertIsNone(layer.runtime_id)


class SessionRecipeTests(unittest.IsolatedAsyncioTestCase):
    async def test_replaced_login_recipe_keys_are_discarded_and_rejoin_gets_a_fresh_catalog(self):
        bot = Bot("RecipeRejoin", protocol=2225)
        self.addAsyncCleanup(bot.close)
        b = bot.protocol.binding

        async def join(*numbers):
            wire = Wire(bot.protocol)
            entries = [b.ShapelessRecipePayload(recipe_id="test:one", net_id=number, tag="crafting_table")
                       for number in numbers]
            for packet in (
                b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE),
                b.StartGamePacket(runtime_id=1, entity_id=1),
                b.CraftingDataPacket(shapeless_recipes=entries),
                b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN),
            ):
                wire.push(packet)
            with patch("endpilot.transport.nethernet.connect", return_value=wire):
                await bot.join_nethernet("http://127.0.0.1:20232")
            return wire

        old = await join(10, 12)
        self.assertIsNone(bot.get_recipe(10))
        latest = bot.get_recipe("test:one")
        self.assertEqual((latest.net_id, latest.kind, latest.tag), (12, "shapeless_recipes", "crafting_table"))
        self.assertIs(bot.get_recipe(12), latest)
        self.assertIsNone(bot.get_recipe("12"))
        await bot.close()
        self.assertTrue(old.closed)

        await join(19)
        self.assertIsNone(bot.get_recipe(10))
        self.assertIsNone(bot.get_recipe(12))
        self.assertEqual(bot.get_recipe("test:one").net_id, 19)


class PacketTimelineTests(unittest.TestCase):
    def test_records_protocol_indices_ticks_and_native_payloads(self):
        timeline = PacketTimeline()
        legacy, stable = Protocol(2193), Protocol(2225)
        old, new = legacy.binding, stable.binding
        player_uuid = UUID(int=7)

        def player_list(binding, **fields):
            kind = binding.PlayerListPacket
            return kind(entries=[kind.AddEntry(
                action=binding.PlayerListPacketType.ADD, uuid=player_uuid,
                id=44, name="Peer", **fields,
            )])

        packets = (
            (legacy, player_list(old)),
            (stable, new.AddPlayerPacket(
                uuid=player_uuid, name="Peer", runtime_id=97, pos=new.Vec3(x=2, y=80, z=-3),
                player_game_type=new.GameType.CREATIVE,
            )),
            (stable, new.RemoveActorPacket(entity_id=44)),
            (stable, player_list(new, play_fab_id="stable-peer")),
            (stable, new.BlockActorDataPacket(
                pos=new.BlockPos(x=7, y=80, z=-2), data=nbt.CompoundTag({
                    "id": nbt.StringTag("Sign"), "raw": nbt.ByteArrayTag([1, 255]),
                    "rows": nbt.ListTag([nbt.CompoundTag({"text": nbt.StringTag("row")})]),
                }),
            )),
            (stable, new.LevelChunkPacket(serialized_chunk=b"\x00\x85\xff")),
            (stable, new.TextPacket(localize=True, body=new.TextPacket.MessageAndParams(
                type=new.TextPacketType.TRANSLATE, message="example.key", params=["Peer"],
            ))),
        )
        for tick, (protocol, packet) in enumerate(packets, start=10):
            timeline._record(protocol, protocol.encode(packet), tick=tick)

        observed = timeline.received()
        self.assertEqual([(entry.index, entry.name) for entry in observed], [
            (0, "PlayerListPacket"), (1, "AddPlayerPacket"), (2, "RemoveActorPacket"),
            (3, "PlayerListPacket"), (4, "BlockActorDataPacket"), (5, "LevelChunkPacket"), (6, "TextPacket"),
        ])
        self.assertEqual([entry.protocol for entry in observed], [2193] + [2225] * 6)
        self.assertEqual([entry.tick for entry in observed], list(range(10, 17)))
        self.assertEqual(timeline.received(since=2), observed[2:])
        self.assertEqual(timeline.received("PlayerListPacket", since=3), (observed[3],))
        native = [Protocol(entry.protocol).decode(entry.raw) for entry in observed]

        legacy_player, = native[0].entries
        self.assertEqual((legacy_player.uuid, legacy_player.id, legacy_player.action),
                         (player_uuid, 44, old.PlayerListPacketType.ADD))
        self.assertFalse(hasattr(legacy_player, "play_fab_id"))
        actor = native[1]
        self.assertEqual((actor.uuid, actor.runtime_id, actor.pos.x, actor.pos.y, actor.pos.z),
                         (player_uuid, 97, 2.0, 80.0, -3.0))
        self.assertEqual(actor.player_game_type, new.GameType.CREATIVE)
        self.assertEqual(native[2].entity_id, 44)
        self.assertEqual(native[3].entries[0].play_fab_id, "stable-peer")
        sign = native[4]
        self.assertEqual((sign.pos.x, sign.pos.y, sign.pos.z), (7, 80, -2))
        self.assertEqual(sign.data["id"].value, "Sign")
        self.assertEqual(list(sign.data["raw"].value), [1, 255])
        self.assertEqual(sign.data["rows"][0]["text"].value, "row")
        self.assertEqual(native[5].serialized_chunk, b"\x00\x85\xff")
        body = native[6].body
        self.assertEqual((body.type, body.message, list(body.params)),
                         (new.TextPacketType.TRANSLATE, "example.key", ["Peer"]))

    def test_opaque_packet_names_stay_consistent_through_queries_and_eviction(self):
        protocol = Protocol(2225)
        binding = protocol.binding
        timeline = PacketTimeline(max_kept=2)
        request = binding.ModalFormRequestPacket
        readable = protocol.encode(request(form_id=19, form_json='{"type":"modal"}'))
        unreadable = protocol.encode(request(form_id=20, form_json='{"type":"modal"}'))
        opaque = f"#{request.ID}"
        decode = Protocol.decode

        def decode_sample(codec, raw):
            if raw == unreadable:
                raise ValueError("controlled decode failure")
            return decode(codec, raw)

        with patch.object(Protocol, "decode", autospec=True, side_effect=decode_sample) as decoded:
            timeline._record(protocol, RawPacket(1023, b"\x01"), tick=22)
            timeline._record(protocol, unreadable, tick=24)
            self.assertEqual([(entry.name, entry.tick) for entry in timeline.received()],
                             [("#1023", 22), (opaque, 24)])
            self.assertEqual(timeline.received(opaque)[0].raw, unreadable)
            unknown, malformed = timeline.received()
            self.assertEqual(unknown.raw, RawPacket(1023, b"\x01"))
            self.assertEqual(unknown._decode_error, "no packet class for this id")
            self.assertEqual(malformed._decode_error, "ValueError: controlled decode failure")
            self.assertEqual(timeline.received(opaque), (malformed,))
            self.assertEqual(timeline.received(request.__name__), ())
            decoded.assert_called_once_with(protocol, unreadable)

            timeline._record(protocol, readable, tick=25)
            self.assertEqual(timeline.received_count(request.__name__), 1)
            observed, = timeline.received(request.__name__)
            self.assertEqual(observed._decoded.form_id, 19)
            self.assertEqual(timeline.received(opaque), (malformed,))

            timeline._record(protocol, protocol.encode(binding.PlayStatusPacket()))
            for name in ("#1023", opaque):
                self.assertEqual(timeline.received(name), ())
                self.assertEqual(timeline.received_count(name), 1)
            self.assertEqual(decoded.call_count, 3)


class JoinedSessionTests(unittest.IsolatedAsyncioTestCase):
    def deliver_spawn(self, wire, *before_spawn):
        b = wire.protocol.binding
        wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        wire.push(b.StartGamePacket(runtime_id=4, entity_id=17))
        for packet in before_spawn:
            wire.push(packet)
        wire.push(b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))

    async def connect(self, bot, wire, *, timeline=None):
        with patch("endpilot.transport.nethernet.connect", return_value=wire):
            await bot.join_address("http://127.0.0.1:20232", timeline=timeline)

    async def deliver_live(self, bot, wire, packet):
        waiter = asyncio.create_task(bot.packets.wait_for_packet(packet.ID, timeout=1))
        await asyncio.sleep(0)
        wire.push(packet)
        await waiter

    async def test_inventory_move_waits_for_the_matching_native_verdict(self):
        bot = Bot("Inventory", protocol=2225)
        self.addAsyncCleanup(bot.close)
        wire = Wire(bot.protocol)
        b = wire.protocol.binding
        carried = b.SerializedNetworkItemStackDescriptor(id=306, stack_size=3, net_id_variant=71)
        self.deliver_spawn(wire, b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=3, item=carried))
        await self.connect(bot, wire)
        await self.deliver_live(bot, wire, b.ContainerOpenPacket(container_id=0, type=b.ContainerType.INVENTORY))
        self.assertEqual(bot.open_window.container_type, "INVENTORY")

        start = len(wire.sent)
        moving = asyncio.create_task(bot.move_inventory_item(3, 5, 2, timeout=1))
        async with asyncio.timeout(1):
            while len(wire.sent) == start:
                await asyncio.sleep(0)
        request, = wire.sent[-1].requests
        action, = request.actions
        self.assertIsInstance(action, b.ItemStackRequestCereal.PlaceActionData)
        self.assertEqual((action.source.slot, action.source.net_id_variant, action.destination.slot, action.amount),
                         (3, 71, 5, 2))
        await self.deliver_live(bot, wire, b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=b.ItemStackRequestId(raw_id=-97), result=b.ItemStackNetResult.ERROR,
        )]))
        self.assertFalse(moving.done())
        self.assertEqual(bot.inventory_slots[3].stack_size, 3)
        self.assertNotIn(5, bot.inventory_slots)

        corrections = [b.ItemStackResponseSlotInfo(
            requested_slot=slot, slot=slot, amount=amount, item_stack_net_id=b.ItemStackNetId(raw_id=net_id),
            custom_name=b.RedactableString(unredacted_string=""), durability_correction=0,
        ) for slot, amount, net_id in ((3, 1, 71), (5, 2, 72))]
        wire.push(b.ItemStackResponsePacket(responses=[b.ItemStackResponseInfo(
            client_request_id=request.client_request_id, result=b.ItemStackNetResult.SUCCESS,
            containers=[b.ItemStackResponseContainerInfo(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER),
                slots=corrections,
            )],
        )]))
        verdict = await moving
        self.assertEqual(verdict.client_request_id.raw_id, request.client_request_id.raw_id)
        self.assertEqual(verdict.result, b.ItemStackNetResult.SUCCESS)
        self.assertEqual((bot.inventory_slots[3].id, bot.inventory_slots[3].stack_size,
                          bot.inventory_slots[5].id, bot.inventory_slots[5].stack_size,
                          bot.inventory_slots[5].net_id_variant), (306, 1, 306, 2, 72))

    async def test_container_window_and_slots_follow_open_close_and_reopen_packets(self):
        bot = Bot("Container", protocol=2225)
        wire = Wire(Protocol(2225))
        b = wire.protocol.binding
        self.addAsyncCleanup(bot.close)
        self.deliver_spawn(wire)
        await self.connect(bot, wire)

        container_id = 5
        position = b.BlockPos(x=7, y=100, z=9)
        item = b.SerializedNetworkItemStackDescriptor(id=19, stack_size=1)
        content = b.InventoryContentPacket(inventory_id=container_id, slots=[item])
        self.assertIsNone(bot.open_window)
        self.assertIsNone(bot.container_slots)
        for entity_unique_id in (-4032, 8125, -1):
            with self.subTest(entity_unique_id=entity_unique_id):
                await self.deliver_live(bot, wire, b.ContainerOpenPacket(
                    container_id=container_id, type=b.ContainerType.CONTAINER,
                    pos=position, entity_unique_id=entity_unique_id,
                ))
                window = bot.open_window
                self.assertEqual((window.container_id, window.container_type, window.position, window.entity_unique_id),
                                 (container_id, "CONTAINER", (7, 100, 9), entity_unique_id))
                self.assertIsNone(bot.container_slots)
                await self.deliver_live(bot, wire, content)
                self.assertIs(bot.open_window, window)
                slot = bot.container_slots[0]
                self.assertEqual((slot.id, slot.stack_size, slot.aux_value, slot.net_id_variant), (19, 1, 0, None))
                await self.deliver_live(bot, wire, b.ContainerClosePacket(
                    container_id=container_id, container_type=b.ContainerType.CONTAINER,
                ))
                self.assertIsNone(bot.open_window)
                self.assertIsNone(bot.container_slots)

    async def test_equipment_view_and_selection_follow_player_packet_order(self):
        bot = Bot("Equipment", protocol=2225)
        wire = Wire(Protocol(2225))
        b = wire.protocol.binding
        self.addAsyncCleanup(bot.close)
        stack = b.SerializedNetworkItemStackDescriptor(id=1, stack_size=2, net_id_variant=71)
        air = b.SerializedNetworkItemStackDescriptor()

        def equipment(actor, slot):
            return b.MobEquipmentPacket(runtime_id=actor, selected_slot=slot, slot=slot,
                                        container_id=b.ContainerID.INVENTORY, item=air)

        self.deliver_spawn(
            wire,
            b.ItemRegistryPacket(items=[b.ItemData(name="minecraft:stone", id=1)]),
            equipment(4, 2), equipment(33, 8),
            b.PlayerHotbarPacket(selected_slot=3, container_id=b.ContainerID.INVENTORY, should_select_slot=True),
            b.InventorySlotPacket(inventory_id=b.ContainerID.INVENTORY, slot=5, item=stack),
            b.InventoryContentPacket(inventory_id=b.ContainerID.ARMOR, slots=[stack, air]),
            b.InventorySlotPacket(inventory_id=b.ContainerID.OFFHAND, slot=0, item=air),
        )
        await self.connect(bot, wire)

        self.assertEqual(bot._inventory.selected_slot, 3)
        self.assertEqual({idx: slot.id for idx, slot in bot.armor_slots.items()}, {0: 1, 1: 0})
        self.assertEqual(bot.offhand_item.stack_size, 0)
        self.assertNotIn(1, bot.inventory_slots)
        await self.deliver_live(bot, wire, equipment(4, 6))
        await self.deliver_live(bot, wire, equipment(33, 7))
        await self.deliver_live(bot, wire, b.PlayerHotbarPacket(
            selected_slot=8, container_id=b.ContainerID.INVENTORY, should_select_slot=False,
        ))
        self.assertEqual(bot._inventory.selected_slot, 6)

        async def cancel_selection():
            wire.before_send = None
            await self.deliver_live(bot, wire, equipment(4, 6))

        wire.before_send = cancel_selection
        self.assertIsNone(await bot.select_hotbar(5))
        sent, = (packet for packet in wire.sent if isinstance(packet, b.MobEquipmentPacket))
        self.assertEqual((sent.runtime_id, sent.selected_slot, sent.item.id, sent.item.stack_size,
                          sent.item.net_id_variant), (4, 5, 1, 2, 71))
        self.assertFalse(any(isinstance(packet, b.PlayerHotbarPacket) for packet in wire.sent))
        self.assertEqual(bot._inventory.selected_slot, 6)

    async def test_hotbar_writeback_uses_submission_order_for_the_next_drop(self):
        for outcome, expected_slot in (("success", 2), ("server correction", 3), ("failed", 1), ("cancelled", 1)):
            with self.subTest(outcome=outcome):
                bot = Bot("ConcurrentSelection", protocol=2225)
                wire = Wire(Protocol(2225))
                b = wire.protocol.binding
                self.deliver_spawn(wire, *(b.InventorySlotPacket(
                    inventory_id=b.ContainerID.INVENTORY, slot=slot,
                    item=b.SerializedNetworkItemStackDescriptor(id=slot, stack_size=2, net_id_variant=70 + slot),
                ) for slot in (1, 2, 3)))
                await self.connect(bot, wire)
                first_emitted = asyncio.Event()
                release_first = asyncio.Event()
                second_entered = asyncio.Event()
                send = wire.send

                async def controlled_send(batch):
                    packet = wire.protocol.decode(next(read_batch(batch)))
                    if isinstance(packet, b.MobEquipmentPacket) and packet.selected_slot == 2:
                        second_entered.set()
                        if outcome == "failed":
                            raise OSError("selection could not be submitted")
                        if outcome == "cancelled":
                            await asyncio.Future()
                    await send(batch)
                    if isinstance(packet, b.MobEquipmentPacket) and packet.selected_slot == 1:
                        first_emitted.set()
                        await release_first.wait()

                wire.send = controlled_send
                first = asyncio.create_task(bot.select_hotbar(1))
                second = None
                try:
                    await asyncio.wait_for(first_emitted.wait(), 1)
                    second = asyncio.create_task(bot.select_hotbar(2))
                    await asyncio.wait_for(second_entered.wait(), 1)
                    if outcome == "cancelled":
                        second.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await second
                    elif outcome == "failed":
                        with self.assertRaisesRegex(OSError, "could not be submitted"):
                            await second
                    else:
                        self.assertIsNone(await second)
                        self.assertEqual(bot._inventory.selected_slot, 2)
                    if outcome == "server correction":
                        await self.deliver_live(bot, wire, b.PlayerHotbarPacket(
                            selected_slot=3, container_id=b.ContainerID.INVENTORY, should_select_slot=True,
                        ))
                    release_first.set()
                    self.assertIsNone(await first)
                    await bot.drop_selected_item(False)
                    selections = [packet.selected_slot for packet in wire.sent
                                  if isinstance(packet, b.MobEquipmentPacket)]
                    self.assertEqual(selections, [1, 2] if outcome in ("success", "server correction") else [1])
                    tx, = (packet.variant_transaction for packet in wire.sent
                           if isinstance(packet, b.InventoryTransactionPacket))
                    _, carried = tx.transaction.actions
                    self.assertEqual((carried.slot, carried.from_item_descriptor.net_id_variant),
                                     (expected_slot, 70 + expected_slot))
                finally:
                    release_first.set()
                    if second is not None:
                        second.cancel()
                        await asyncio.gather(second, return_exceptions=True)
                    await asyncio.gather(first, return_exceptions=True)
                    await bot.close()

    async def test_fifth_executed_tick_keeps_cursor_after_late_announcement(self):
        clock = ManualClock()
        bot = Bot("ClientClock", protocol=2225)
        wire = Wire(Protocol(2225))
        b = wire.protocol.binding
        self.addAsyncCleanup(bot.close)
        timeline = PacketTimeline()
        with clock.patch_scheduler():
            joining = asyncio.create_task(self.connect(bot, wire, timeline=timeline))
            await clock.wake_at(170)  # The scheduled slot at 50 expired during the late wake.
            await clock.wake_at(200)
            await clock.wake_at(250)
            self.assertFalse(joining.done())
            self.deliver_spawn(wire)
            await joining
            self.assertEqual(await bot.wait_ticks(0), 2)

            ready = asyncio.create_task(bot.wait_ticks(5))
            await asyncio.sleep(0)
            for step in (300, 350, 400, 450):
                await clock.wake_at(step)
                self.assertFalse(ready.done())
            announcement = b.TextPacket(body=b.TextPacket.MessageOnly(
                type=TextPacketType.TEXT_OBJECT,
                message='{"rawtext":[{"translate":"%multiplayer.player.joined","with":["LatePlayer"]}]}',
            ))
            await self.deliver_live(bot, wire, announcement)
            self.assertFalse(ready.done())
            await clock.wake_at(500)
            await asyncio.wait_for(ready, timeout=1)
            self.assertEqual(await bot.wait_ticks(0), 7)
            cursor = timeline.next_index
            joined, = timeline.received("TextPacket")
            self.assertEqual((joined.index, joined.tick), (cursor - 1, 6))
            self.assertEqual(wire.protocol.decode(joined.raw).body.message, announcement.body.message)

            text = b.TextPacket(body=b.TextPacket.AuthorAndMessage(
                type=TextPacketType.CHAT, author="LatePlayer", message="after ready",
            ))
            await self.deliver_live(bot, wire, text)
            await clock.wake_at(550)
            self.assertEqual(bot.get_tick(), 8)
            observed, = timeline.received("TextPacket", since=cursor)
            self.assertEqual(observed.tick, 7)
            body = wire.protocol.decode(observed.raw).body
            self.assertEqual((body.type, body.author, body.message),
                             (TextPacketType.CHAT, "LatePlayer", "after ready"))
            self.assertFalse(any(isinstance(packet, b.PlayerAuthInputPacket) for packet in wire.sent))
            await bot.close()

    async def test_tick_wait_stops_on_close_disconnect_packet_and_reader_failure(self):
        for ended in ("close", "disconnect", "wire"):
            with self.subTest(ended=ended):
                clock = ManualClock()
                bot = Bot("ClientClock", protocol=2225)
                wire = Wire(Protocol(2225))
                self.deliver_spawn(wire)
                with clock.patch_scheduler():
                    await self.connect(bot, wire)
                    ready = asyncio.create_task(bot.wait_ticks(5))
                    await asyncio.sleep(0)
                    if ended == "close":
                        await bot.close()
                    elif ended == "disconnect":
                        wire.push(wire.protocol.binding.DisconnectPacket())
                    else:
                        wire.incoming.put_nowait(OSError("wire lost"))
                    with self.assertRaisesRegex(ConnectionError, "clock closed"):
                        await asyncio.wait_for(ready, timeout=1)
                    if ended == "wire":
                        with self.assertRaisesRegex(OSError, "wire lost"):
                            await bot.close()
                    else:
                        await bot.close()
                    self.assertTrue(wire.closed)

                fresh_clock = ManualClock()
                fresh_wire = Wire(wire.protocol)
                self.deliver_spawn(fresh_wire)
                with fresh_clock.patch_scheduler():
                    await self.connect(bot, fresh_wire)
                    self.assertEqual(await bot.wait_ticks(0), 0)
                    await fresh_clock.wake_at(50)
                    self.assertEqual(await bot.wait_ticks(0), 1)
                    await bot.close()

    async def test_leaving_during_loading_drains_the_old_connection_before_rejoining(self):
        clock = ManualClock()
        bot = Bot("Loading", protocol=2225)
        wire = Wire(Protocol(2225))
        fresh = Wire(wire.protocol)
        b = wire.protocol.binding
        wire.push(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        wire.push(b.StartGamePacket(runtime_id=4, entity_id=17))
        self.deliver_spawn(fresh)
        closing, allow_close = asyncio.Event(), asyncio.Event()
        original_close = wire.close

        async def delayed_close():
            closing.set()
            await allow_close.wait()
            await original_close()

        wire.close = delayed_close
        self.addAsyncCleanup(bot.close)
        self.addCleanup(allow_close.set)
        with clock.patch_scheduler():
            joining = asyncio.create_task(self.connect(bot, wire))
            await clock.wake_at(50)
            self.assertFalse(joining.done())
            with self.assertRaisesRegex(RuntimeError, "not joined"):
                _ = bot.packets
            self.assertEqual(bot.get_tick(), 1)
            self.assertEqual(await bot.wait_ticks(0), 1)
            loaded_ticks = asyncio.create_task(bot.wait_ticks(1))
            expired_ticks = asyncio.create_task(bot.wait_ticks(3))
            await asyncio.sleep(0)
            await clock.wake_at(100)
            self.assertEqual(await asyncio.wait_for(loaded_ticks, 1), 2)
            self.assertFalse(expired_ticks.done())

            leaving = asyncio.create_task(bot.close())
            await asyncio.wait_for(closing.wait(), 1)
            try:
                self.assertFalse(leaving.done())
                with self.assertRaisesRegex(ConnectionError, "clock closed"):
                    await asyncio.wait_for(expired_ticks, 1)
            finally:
                allow_close.set()
            await asyncio.wait_for(leaving, 1)
            with self.assertRaises(asyncio.CancelledError):
                await joining
            self.assertTrue(wire.closed)
            with self.assertRaisesRegex(RuntimeError, "no active connection"):
                bot.get_tick()

        fresh_clock = ManualClock()
        with fresh_clock.patch_scheduler():
            await self.connect(bot, fresh)
            self.assertEqual(bot.get_tick(), 0)
            await fresh_clock.wake_at(50)
            self.assertEqual(await bot.wait_ticks(0), 1)
            await bot.close()
        self.assertTrue(fresh.closed)
