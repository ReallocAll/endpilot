"""RakNet discovery, envelope, and encryption at the transport's wire boundary."""

import asyncio
from dataclasses import FrozenInstanceError
import errno
import socket
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import raknet.asyncio
from raknet import _peer

from endpilot import Bot
from endpilot.protocol import Protocol, read_batch, write_batch
from endpilot.transport.raknet import (
    DiscoveredRakNetServer, RakNetServerStatus, RakNetTransport, advertised_protocol, connect,
    discover_lan_servers, query_server_status,
)


class Peer:
    def __init__(self):
        self.frames = asyncio.Queue()
        self.sent = []

    async def send(self, data, **options):
        self.sent.append((data, options))

    async def recv(self):
        return await self.frames.get()

    async def close(self):
        pass


class LanDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    magic = bytes.fromhex("00ffff00fefefefefdfdfdfd12345678")
    address = "127.0.0.1"

    def udp_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.setblocking(False)
        sock.bind((self.address, 0))
        return sock

    async def receive_ping(self, sock):
        ping, client = await asyncio.wait_for(asyncio.get_running_loop().sock_recvfrom(sock, 65535), 2)
        self.assertEqual(len(ping), 33)
        self.assertEqual(ping[0], 0x01)
        self.assertEqual(ping[9:25], self.magic)
        self.assertEqual(client[0], self.address)
        return ping[1:9], client

    def assert_socket_released(self, address):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(address)

    @classmethod
    def pong(cls, echo, guid, advertisement):
        return b"\x1c" + echo + guid.to_bytes(8, "big") + cls.magic + len(advertisement).to_bytes(2, "big") + advertisement

    async def test_lan_discovery_filters_and_deduplicates_replies_from_two_sources(self):
        first, second = self.udp_socket(), self.udp_socket()
        loop = asyncio.get_running_loop()
        first_address, second_address = first.getsockname(), second.getsockname()
        first_motd = "區域遊戲" * 11
        body = f"MCPE;{first_motd};2225;1.26.65;0;7;999;World;Survival;1;24800;24801;".encode()
        self.assertGreaterEqual(len(body), 128)
        guid = 0xFF11223344556677
        with patch.object(loop, "sock_sendto", wraps=loop.sock_sendto) as send:
            discovery = asyncio.create_task(discover_lan_servers(
                local_ip=self.address, broadcast_ip=self.address, port=first_address[1], timeout=0.75,
            ))
            try:
                echo, client = await self.receive_ping(first)
                (owned_socket, _, destination), _ = send.call_args
                self.assertEqual(destination, first_address)
                self.assertEqual(owned_socket.getsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST), 1)
                self.assertFalse(owned_socket.getblocking())
                with self.assertRaises(OSError):
                    owned_socket.getpeername()
                valid = self.pong(echo, guid, body)
                invalid = (
                    b"",
                    b"\x1d" + valid[1:],
                    self.pong(bytes([echo[0] ^ 1]) + echo[1:], guid, body),
                    valid[:17] + b"\xff" + valid[18:],
                    valid[:34],
                    valid[:-1],
                    valid + b"\x00",
                    valid[:33] + body,
                    self.pong(echo, guid, b""),
                    self.pong(echo, guid, b"OTHER;Third;2225;1.26.65;0;7;"),
                    self.pong(echo, guid, b"MCPE;\xff;2225;1.26.65;0;7;"),
                    self.pong(echo, guid, b"MCPE;OnlyProtocol;2225;"),
                )
                for data in invalid:
                    first.sendto(data, client)
                first.sendto(valid, client)
                other = b"MCPE;Second;2193;1.26.52;1;8;"
                first.sendto(self.pong(echo, guid, other), client)
                await asyncio.sleep(0.025)
                self.assertFalse(discovery.done())
                second.sendto(self.pong(echo, guid, other), client)
                third = b"MCPE;SameEndpoint;2225;1.26.65;0;7;"
                first.sendto(self.pong(echo, guid + 1, third), client)
                result = await discovery
            finally:
                if not discovery.done():
                    discovery.cancel()
                await asyncio.gather(discovery, return_exceptions=True)
        self.assertEqual(result, (
            DiscoveredRakNetServer(first_address, guid, RakNetServerStatus(first_motd, 2225, "1.26.65", 0, 7, 24800, 24801)),
            DiscoveredRakNetServer(second_address, guid, RakNetServerStatus("Second", 2193, "1.26.52", 1, 8)),
            DiscoveredRakNetServer(first_address, guid + 1, RakNetServerStatus("SameEndpoint", 2225, "1.26.65", 0, 7)),
        ))
        with self.assertRaises(FrozenInstanceError):
            result[0].server_guid = 1
        send.assert_awaited_once()
        self.assertEqual(owned_socket.fileno(), -1)
        self.assert_socket_released(client)
        with self.assertRaises(BlockingIOError):
            first.recvfrom(65535)

    async def test_lan_discovery_quiet_timeout_and_cancel_release_the_client_port(self):
        server = self.udp_socket()
        loop = asyncio.get_running_loop()
        for timeout in (0, 0.1, 10):
            with self.subTest(timeout=timeout):
                started = loop.time()
                discovery = asyncio.create_task(discover_lan_servers(
                    local_ip=self.address, broadcast_ip=self.address, port=server.getsockname()[1], timeout=timeout,
                ))
                try:
                    _, client = await self.receive_ping(server)
                    if timeout == 10:
                        discovery.cancel("discovery cancelled by caller")
                        with self.assertRaisesRegex(asyncio.CancelledError, "discovery cancelled by caller"):
                            await discovery
                    else:
                        self.assertEqual(await discovery, ())
                        self.assertGreaterEqual(loop.time() - started, timeout)
                finally:
                    if not discovery.done():
                        discovery.cancel()
                    await asyncio.gather(discovery, return_exceptions=True)
                self.assert_socket_released(client)
                with self.assertRaises(BlockingIOError):
                    server.recvfrom(65535)

    @unittest.skipUnless(sys.platform == "win32", "Winsock reports UDP port unreachable through recvfrom")
    async def test_lan_discovery_windows_port_unreachable_waits_for_deadline(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((self.address, 0))
            port = sock.getsockname()[1]
        loop = asyncio.get_running_loop()
        real_recv = loop.sock_recvfrom
        feedback = []

        async def observe_receive(sock, size):
            try:
                return await real_recv(sock, size)
            except ConnectionResetError as error:
                feedback.append(error.winerror)
                raise

        started = loop.time()
        with patch.object(loop, "sock_recvfrom", observe_receive):
            self.assertEqual(await discover_lan_servers(local_ip=self.address, broadcast_ip=self.address,
                                                        port=port, timeout=0.1), ())
        self.assertEqual(feedback, [10054])
        self.assertGreaterEqual(loop.time() - started, 0.1)

    async def test_lan_discovery_ignores_only_the_windows_udp_feedback(self):
        loop = asyncio.get_running_loop()
        real_recv = loop.sock_recvfrom
        unreachable = ConnectionResetError(errno.ECONNRESET, "Windows UDP port unreachable")
        unreachable.winerror = 10054
        for failure in (unreachable, ConnectionResetError(errno.ECONNRESET, "unrelated reset"),
                        OSError(errno.EBADF, "receive socket failure")):
            with self.subTest(winerror=getattr(failure, "winerror", None), errno=failure.errno):
                server = self.udp_socket()
                client_socket = None

                async def receive_with_feedback(sock, size):
                    nonlocal client_socket
                    if sock is not server and client_socket is None:
                        client_socket = sock
                        raise failure
                    return await real_recv(sock, size)

                with patch.object(loop, "sock_recvfrom", receive_with_feedback):
                    discovery = asyncio.create_task(discover_lan_servers(
                        local_ip=self.address, broadcast_ip=self.address, port=server.getsockname()[1], timeout=0.3,
                    ))
                    try:
                        echo, client = await self.receive_ping(server)
                        if failure is unreachable:
                            server.sendto(self.pong(echo, 5, b"MCPE;StillHere;2225;1.26.65;0;7;"), client)
                            (found,) = await discovery
                            self.assertEqual(found.status.motd, "StillHere")
                        else:
                            with self.assertRaises(OSError) as raised:
                                await discovery
                            self.assertIs(raised.exception, failure)
                    finally:
                        if not discovery.done():
                            discovery.cancel()
                        await asyncio.gather(discovery, return_exceptions=True)
                self.assertEqual(client_socket.fileno(), -1)
                self.assert_socket_released(client)

    async def test_lan_discovery_rejects_a_late_pong_from_a_reused_port_in_the_same_millisecond(self):
        server = self.udp_socket()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((self.address, 0))
            reused = sock.getsockname()
        real_bind = socket.socket.bind

        def bind_reused_port(sock, address):
            self.assertEqual(address, (self.address, 0))
            return real_bind(sock, reused)

        options = {"local_ip": self.address, "broadcast_ip": self.address, "port": server.getsockname()[1]}
        with (
            patch.object(socket.socket, "bind", bind_reused_port),
            # Control the clock read used by the previous implementation.
            patch("endpilot.transport.raknet.time_ns", create=True, return_value=1_788_000_000_000_000_000),
        ):
            self.assertEqual(await discover_lan_servers(**options, timeout=0), ())
            first_echo, first_client = await self.receive_ping(server)
            discovery = asyncio.create_task(discover_lan_servers(**options, timeout=0.3))
            try:
                second_echo, second_client = await self.receive_ping(server)
                self.assertEqual(first_client, second_client)
                self.assertEqual(second_client, reused)
                server.sendto(self.pong(first_echo, 5, b"MCPE;Old;2225;1.26.65;1;7;"), second_client)
                server.sendto(self.pong(second_echo, 5, b"MCPE;Current;2225;1.26.65;2;7;"), second_client)
                (found,) = await discovery
                self.assertEqual(found.status.motd, "Current")
                self.assertNotEqual(first_echo, second_echo)
            finally:
                if not discovery.done():
                    discovery.cancel()
                await asyncio.gather(discovery, return_exceptions=True)
        self.assert_socket_released(reused)

    async def test_lan_discovery_validates_options_and_preserves_bind_and_send_errors(self):
        invalid = (
            {"local_ip": "::1"}, {"broadcast_ip": "localhost"}, {"port": 0}, {"port": True},
            {"port": 65536}, {"timeout": float("nan")}, {"timeout": float("inf")}, {"timeout": -1},
        )
        with patch.object(socket, "socket") as create:
            for options in invalid:
                with self.subTest(options=options), self.assertRaises(ValueError):
                    await discover_lan_servers(**options)
            with self.assertRaises(TypeError):
                await discover_lan_servers(local_ip=0)
            create.assert_not_called()

        bind_error = OSError(errno.EADDRNOTAVAIL, "local bind failed")
        bind_sockets = []

        def reject_bind(sock, _address):
            bind_sockets.append(sock)
            raise bind_error

        with patch.object(socket.socket, "bind", reject_bind):
            with self.assertRaises(OSError) as bound:
                await discover_lan_servers(local_ip=self.address, broadcast_ip=self.address)
            self.assertIs(bound.exception, bind_error)
        (bound_socket,) = bind_sockets
        self.assertEqual(bound_socket.fileno(), -1)

        send_error = TimeoutError(errno.ETIMEDOUT, "local send failed")
        with patch.object(asyncio.get_running_loop(), "sock_sendto", side_effect=send_error) as send:
            with self.assertRaises(TimeoutError) as sent:
                await discover_lan_servers(local_ip=self.address, broadcast_ip=self.address)
            self.assertIs(sent.exception, send_error)
            self.assertEqual(send.call_args.args[0].fileno(), -1)


class RakNetTests(unittest.IsolatedAsyncioTestCase):
    def assert_peer_released(self, peer, port):
        self.assertFalse(peer._pump.is_alive())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("0.0.0.0", port))

    async def test_cancelled_native_startup_releases_ping_and_dial_peers(self):
        original_init = _peer.Peer.__init__
        original_close = raknet.asyncio.Peer.close
        loop = asyncio.get_running_loop()
        for operation in (advertised_protocol, connect, query_server_status):
            with self.subTest(operation=operation.__name__):
                startup_entered, constructed, close_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
                resume_startup, resume_close = threading.Event(), asyncio.Event()
                peers = []

                def delayed_init(peer, *args, **kwargs):
                    loop.call_soon_threadsafe(startup_entered.set)
                    if not resume_startup.wait(5):
                        raise TimeoutError("test did not release native startup")
                    original_init(peer, *args, **kwargs)
                    peers.append((peer, peer.local_address[1]))
                    loop.call_soon_threadsafe(constructed.set)

                async def delayed_close(peer, timeout=0.5):
                    close_entered.set()
                    await resume_close.wait()
                    await original_close(peer, timeout)

                with (
                    patch.object(_peer.Peer, "__init__", delayed_init),
                    patch.object(raknet.asyncio.Peer, "close", delayed_close),
                ):
                    running = asyncio.create_task(operation("127.0.0.1", 9))
                    try:
                        async with asyncio.timeout(8):
                            await startup_entered.wait()
                            running.cancel("cancelled during startup")
                            await asyncio.sleep(0)
                            self.assertFalse(running.done())
                            resume_startup.set()
                            await close_entered.wait()
                            running.cancel("cancelled again during cleanup")
                            await asyncio.sleep(0)
                            self.assertFalse(running.done())
                            resume_close.set()
                            with self.assertRaisesRegex(asyncio.CancelledError, "cancelled during startup"):
                                await running
                            (peer, port), = peers
                            self.assert_peer_released(peer, port)
                    finally:
                        resume_startup.set()
                        resume_close.set()
                        await asyncio.gather(running, return_exceptions=True)
                        await asyncio.wait_for(constructed.wait(), 5)
                        for peer, _ in peers:
                            await original_close(peer, 0)

    async def test_candidate_deadline_during_probe_cleanup_stops_before_dial(self):
        original_init = _peer.Peer.__init__
        loop = asyncio.get_running_loop()
        started, deadline_elapsed = asyncio.Event(), asyncio.Event()
        resume = threading.Event()
        peers = []
        bot = Bot(protocol=None)
        self.addAsyncCleanup(bot.close)

        def delayed_init(peer, *args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            if not resume.wait(5):
                raise TimeoutError("test did not release native startup")
            original_init(peer, *args, **kwargs)
            peers.append((peer, peer.local_address[1]))

        with (
            patch.object(_peer.Peer, "__init__", delayed_init),
            patch("endpilot.transport.raknet.connect") as dial,
        ):
            joining = asyncio.create_task(bot.join_raknet("127.0.0.1", 9, timeout=0.3))
            try:
                async with asyncio.timeout(6):
                    await started.wait()
                    loop.call_later(0.4, deadline_elapsed.set)
                    await deadline_elapsed.wait()
                    self.assertFalse(joining.done())
                    resume.set()
                    with self.assertRaises(TimeoutError):
                        await joining
                dial.assert_not_awaited()
                self.assertEqual(bot.protocol.number, 2225)
                (peer, port), = peers
                self.assert_peer_released(peer, port)
            finally:
                resume.set()
                await asyncio.gather(joining, return_exceptions=True)
                for peer, _ in peers:
                    await peer.close(0)

    async def test_server_status_reads_native_pongs_without_connecting(self):
        motd = "地底世界" * 11
        announcement = f"MCPE;{motd};3100;10.2.3;0;7;123;World;Survival;1;24800;24801;0;0;".encode()
        self.assertGreaterEqual(len(announcement), 128)
        self.assertLess(len(announcement), 256)
        framed = len(announcement).to_bytes(2, "big") + announcement
        async with asyncio.timeout(10), await raknet.asyncio.create_server(
            ("127.0.0.1", 0), offline_ping_response=framed,
        ) as server:
            address = server.local_address
            with patch.object(raknet.asyncio.Peer, "connect", side_effect=AssertionError("status attempted login")) as dial:
                status = await query_server_status(*address)
                self.assertEqual(status, RakNetServerStatus(motd, 3100, "10.2.3", 0, 7, 24800, 24801))
                with self.assertRaises(FrozenInstanceError):
                    status.online_players = 1
                self.assertEqual(await advertised_protocol(*address), 3100)
                server.raw.set_offline_ping_response(b"MCPE;Local;2225;1.26.60;1;7;")
                self.assertEqual(await query_server_status(*address), RakNetServerStatus("Local", 2225, "1.26.60", 1, 7))
                server.raw.set_offline_ping_response(b"")
                self.assertIsNone(await query_server_status(*address))
                with self.assertRaisesRegex(ValueError, "has no valid protocol"):
                    await advertised_protocol(*address)
                dial.assert_not_awaited()

    async def test_status_validation_does_not_expand_protocol_only_requirements(self):
        address = ("127.0.0.1", 20000)
        complete = b"MCPE;World;2225;1.26.60;0;7"
        invalid = (
            b"MCPE;World;2193",
            b"\x00\x06" + complete,
            b"\xff" + complete,
            b"MCPE;World;0;1.26.60;0;7",
            b"MCPE;World;2225;1.26.60;unknown;7",
            b"MCPE;World;2225;1.26.60;0;-7",
            complete + b";123;World;Survival;1;65536;24801;",
        )
        ping = AsyncMock()
        peer = SimpleNamespace(ping=ping, close=AsyncMock())
        with patch("endpilot.transport.raknet._create_peer", return_value=peer):
            for payload in invalid:
                with self.subTest(payload=payload):
                    ping.reset_mock()
                    peer.close.reset_mock()
                    ping.return_value = SimpleNamespace(data=payload)
                    with self.assertRaisesRegex(ValueError, "Invalid RakNet server status advertisement"):
                        await query_server_status(*address)
                    ping.assert_awaited_once_with(address)
                    peer.close.assert_awaited_once_with(0)
            ping.return_value = SimpleNamespace(data=invalid[0])
            self.assertEqual(await advertised_protocol(*address), 2193)
            ping.return_value = SimpleNamespace(data=complete + b";123;World;Survival;1;;24801;")
            self.assertEqual(await query_server_status(*address), RakNetServerStatus("World", 2225, "1.26.60", 0, 7, None, 24801))
            ping.return_value = SimpleNamespace(data=b"\x00\x00")
            self.assertIsNone(await query_server_status(*address))
            ping.side_effect = TimeoutError
            peer.close.reset_mock()
            with self.assertRaisesRegex(TimeoutError, "RakNet status query timed out"):
                await query_server_status(*address)
            peer.close.assert_awaited_once_with(0)

    async def test_protocol_discovery_finds_its_marker_in_legacy_and_binary_prefixes(self):
        address = ("127.0.0.1", 20000)
        # The first two bytes happen to equal the remaining length, but the
        # second byte belongs to the legacy MCPE marker.
        legacy = b"\x00MCPE;World;2225;1.26.60;0;7;".ljust(79, b"x")
        self.assertEqual(int.from_bytes(legacy[:2], "big"), len(legacy) - 2)
        ping = AsyncMock()
        peer = SimpleNamespace(ping=ping, close=AsyncMock())
        with patch("endpilot.transport.raknet._create_peer", return_value=peer):
            ping.return_value = SimpleNamespace(data=legacy)
            self.assertEqual(await advertised_protocol(*address), 2225)
            with self.assertRaisesRegex(ValueError, "Invalid RakNet server status advertisement"):
                await query_server_status(*address)

            ping.return_value = SimpleNamespace(data=b"\xff\x80MCPE;World;2193")
            self.assertEqual(await advertised_protocol(*address), 2193)
            ping.return_value = SimpleNamespace(data=b"OTHER;World;2225;1.26.60;0;7")
            with self.assertRaisesRegex(ValueError, "has no valid protocol"):
                await advertised_protocol(*address)

    async def test_native_loopback_transfer_gives_transport_ownership_of_dial_peer(self):
        announcement = b"MCPE;Loopback;2193;1.26.52"
        async with asyncio.timeout(8), await raknet.asyncio.create_server(
            ("127.0.0.1", 0), offline_ping_response=announcement,
        ) as server:
            address = server.local_address
            self.assertEqual(await advertised_protocol(*address), 2193)
            client = await connect(*address)
            peer = client._peer
            port = peer.local_address[1]
            try:
                async with await server.accept() as incoming:
                    await client.send(b"bedrock batch")
                    self.assertEqual(await incoming.recv(), b"\xfebedrock batch")
                    self.assertTrue(peer._pump.is_alive())
            finally:
                await client.close()
            self.assert_peer_released(peer, port)

    async def test_native_connection_timeout_is_set_before_the_first_bedrock_packet(self):
        protocol = Protocol(2193)
        binding = protocol.binding
        lookup = raknet.raw.RakPeer.get_system_address_from_guid
        set_timeout = raknet.raw.RakPeer.set_timeout_time
        send = RakNetTransport.send

        for configured, timeout_ms in ((2193, None), (2193, 2000), (None, 7000)):
            with self.subTest(configured=configured, timeout_ms=timeout_ms):
                bot = Bot(protocol=configured)
                events = []
                server_done = asyncio.Event()

                def observe_lookup(native, guid):
                    address = lookup(native, guid)
                    events.append(("lookup", native, guid.g, address))
                    return address

                def observe_set(native, value, address):
                    events.append(("set", native, value, address))
                    return set_timeout(native, value, address)

                async def observe_send(transport, data):
                    if transport._peer is not None and not any(event[0] == "send" for event in events):
                        (raw,) = read_batch(data)
                        events.append(("send", protocol.decode(raw)))
                    await send(transport, data)

                async def serve(server):
                    async with await server.accept() as connection:
                        wire = RakNetTransport(connection)
                        (raw,) = read_batch(await wire.recv())
                        self.assertEqual(protocol.decode(raw).client_network_version, 2193)
                        settings = binding.NetworkSettingsPacket(compression_algorithm=binding.PacketCompressionAlgorithm.NONE)
                        await wire.send(write_batch([protocol.encode(settings)]))
                        (raw,) = read_batch(await wire.recv())
                        login = protocol.decode(raw)
                        self.assertIsInstance(login, binding.LoginPacket)
                        self.assertEqual(login.client_network_version, 2193)
                        await wire.send(write_batch(protocol.encode(packet) for packet in (
                            binding.StartGamePacket(runtime_id=13, entity_id=27),
                            binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN),
                        )))
                        await server_done.wait()

                async with asyncio.timeout(12), await raknet.asyncio.create_server(
                    ("127.0.0.1", 0), offline_ping_response=b"MCPE;Loopback;2193;1.26.52",
                ) as server, asyncio.TaskGroup() as tasks:
                    tasks.create_task(serve(server))
                    try:
                        with (
                            patch.object(raknet.raw.RakPeer, "get_system_address_from_guid", observe_lookup),
                            patch.object(raknet.raw.RakPeer, "set_timeout_time", observe_set),
                            patch.object(raknet.raw.RakPeer, "get_timeout_time", side_effect=AssertionError("used getter")),
                            patch.object(RakNetTransport, "send", observe_send),
                        ):
                            await bot.join_raknet("localhost", server.local_address[1],
                                                  raknet_connection_timeout_ms=timeout_ms)
                        transport = bot.packets.transport
                        peer = transport._peer
                        local_port = peer.local_address[1]
                        self.assertEqual(bot.protocol.number, 2193)
                        self.assertIsInstance(events[-1][1], binding.RequestNetworkSettingsPacket)
                        if timeout_ms is None:
                            self.assertEqual([event[0] for event in events], ["send"])
                        else:
                            self.assertEqual([event[0] for event in events], ["lookup", "set", "send"])
                            _, native, guid, address = events[0]
                            self.assertEqual(guid, transport._connection.guid)
                            self.assertEqual(address.to_string(False), "127.0.0.1")
                            self.assertEqual(address.get_port(), server.local_address[1])
                            self.assertEqual(events[1], ("set", native, timeout_ms, address))
                            self.assertIs(native, peer.raw)
                    finally:
                        server_done.set()
                        await bot.close()
                    self.assert_peer_released(peer, local_port)

    async def test_native_connection_timeout_failures_close_the_dial_peer_without_login(self):
        raw = raknet.raw
        sentinel = raw.RakPeer().get_system_address_from_guid(raw.RakNetGUID(17))
        self.assertEqual(sentinel, raw.UNASSIGNED_SYSTEM_ADDRESS)
        self.assertIsNot(sentinel, raw.UNASSIGNED_SYSTEM_ADDRESS)
        address = raw.SystemAddress("127.0.0.1", 21932)
        for stage in ("unassigned", "lookup", "set"):
            with self.subTest(stage=stage):
                failure = OSError(errno.EINVAL, f"{stage} failed")
                cleanup = OSError(errno.EBADF, "dial cleanup failed")
                native = SimpleNamespace(
                    get_system_address_from_guid=Mock(return_value=sentinel if stage == "unassigned" else address),
                    set_timeout_time=Mock(),
                )
                if stage == "lookup":
                    native.get_system_address_from_guid.side_effect = failure
                if stage == "set":
                    native.set_timeout_time.side_effect = failure
                connection = SimpleNamespace(guid=79, send=AsyncMock())
                peer = SimpleNamespace(connect=AsyncMock(return_value=connection), raw=native,
                                       close=AsyncMock(side_effect=cleanup if stage == "set" else None))
                bot = Bot(protocol=2193)
                with patch("endpilot.transport.raknet._create_peer", return_value=peer):
                    with self.assertRaises(ConnectionError if stage == "unassigned" else OSError) as caught:
                        await bot.join_raknet("127.0.0.1", 19132, raknet_connection_timeout_ms=2000)
                if stage == "unassigned":
                    self.assertIn("address is unavailable", str(caught.exception))
                else:
                    self.assertIs(caught.exception, failure)
                if stage == "set":
                    native.set_timeout_time.assert_called_once_with(2000, address)
                    self.assertIn(repr(cleanup), " ".join(failure.__notes__))
                else:
                    native.set_timeout_time.assert_not_called()
                guid, = native.get_system_address_from_guid.call_args.args
                self.assertIsInstance(guid, raw.RakNetGUID)
                self.assertEqual(guid.g, connection.guid)
                peer.close.assert_awaited_once_with(0)
                connection.send.assert_not_awaited()
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = bot.packets

    async def test_native_timeout_option_leaves_the_join_deadline_in_seconds(self):
        async def stall(_target):
            await asyncio.Future()

        peer = SimpleNamespace(connect=AsyncMock(side_effect=stall), raw=Mock(), close=AsyncMock())
        with patch("endpilot.transport.raknet._create_peer", return_value=peer):
            async with asyncio.timeout(2):
                with self.assertRaises(TimeoutError):
                    await Bot(protocol=2193).join_raknet("127.0.0.1", timeout=0.05, raknet_connection_timeout_ms=7000)
        peer.raw.get_system_address_from_guid.assert_not_called()
        peer.close.assert_awaited_once_with(0)

    async def test_repeated_join_cancellation_releases_unpublished_session(self):
        bot = Bot(protocol=None)
        loop = asyncio.get_running_loop()
        installed = []
        cancellations = []
        spawns = []
        ends = []
        peer_done = asyncio.Event()
        tail_read = asyncio.Event()

        async def serve(server, number):
            protocol = Protocol(number)
            binding = protocol.binding
            async with await server.accept() as connection:
                wire = RakNetTransport(connection)
                raw, = read_batch(await wire.recv())
                request = protocol.decode(raw)
                self.assertIsInstance(request, binding.RequestNetworkSettingsPacket)
                self.assertEqual(request.client_network_version, number)
                settings = binding.NetworkSettingsPacket(compression_algorithm=binding.PacketCompressionAlgorithm.NONE)
                await wire.send(write_batch([protocol.encode(settings)]))
                raw, = read_batch(await wire.recv())
                login = protocol.decode(raw)
                self.assertIsInstance(login, binding.LoginPacket)
                self.assertEqual(login.client_network_version, number)
                start = binding.StartGamePacket(runtime_id=13, entity_id=27)
                spawn = binding.PlayStatusPacket(status=binding.PlayStatus.PLAYER_SPAWN)
                tail = binding.SetHealthPacket(health=17)
                await wire.send(write_batch(protocol.encode(packet) for packet in (start, spawn, tail)))
                await peer_done.wait()

        def observe_spawn(kind):
            packets = bot.packets
            spawns.append((kind, bot.protocol, packets.protocol))
            health_id = packets.protocol.binding.SetHealthPacket.ID

            def observe_tail(raw):
                if raw.packet_id == health_id:
                    spawns.append(("tail", packets.protocol.decode(raw).health))
                    tail_read.set()

            packets.subscribe_raw(observe_tail)

        start_session = bot._start_session

        def cancel(message):
            cancellations.append(joining.cancel(message))

        def cancel_before_publish(session, **options):
            start_session(session, **options)
            with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                _ = bot.packets
            packets = session.packets
            peer = packets.transport._peer
            tasks = (packets._reader_task, bot._movement._ticker, session.clock._task)
            installed.append((bot.protocol.number, packets.protocol.number, peer, peer.local_address[1],
                              tasks))
            loop.call_soon(cancel, "first cancellation")
            loop.call_soon(loop.call_soon, cancel, "second cancellation")

        async with asyncio.timeout(12), await raknet.asyncio.create_server(
            ("127.0.0.1", 0), offline_ping_response=b"MCPE;Loopback;2225;1.26.66",
        ) as server, asyncio.TaskGroup() as tasks:
            try:
                tasks.create_task(serve(server, 2225))
                await bot.join_raknet(*server.local_address)
                published = bot.protocol
                await bot.close()
                bot.subscribe_spawns(observe_spawn)
                bot.subscribe_session_end(ends.append)
                server.raw.set_offline_ping_response(b"MCPE;Loopback;2193;1.26.52")
                tasks.create_task(serve(server, 2193))
                with patch.object(bot, "_start_session", side_effect=cancel_before_publish):
                    joining = asyncio.create_task(bot.join_raknet(*server.local_address))
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await joining

                (before, selected, peer, port, background), = installed
                self.assertEqual((before, selected), (2225, 2193))
                self.assertEqual(cancellations, [True, True])
                self.assert_peer_released(peer, port)
                self.assertTrue(all(task.done() for task in background))
                self.assertEqual(caught.exception.args, ("first cancellation",))
                self.assertIs(bot.protocol, published)
                self.assertEqual(spawns, [])
                self.assertEqual(ends, [])
                with self.assertRaisesRegex(RuntimeError, "player has not joined"):
                    _ = bot.packets

                tasks.create_task(serve(server, 2193))
                await bot.join_raknet(*server.local_address)
                await tail_read.wait()
                self.assertEqual(bot.protocol.number, 2193)
                self.assertEqual(spawns, [("initial", bot.protocol, bot.protocol), ("tail", 17)])
            finally:
                peer_done.set()
                await bot.close()

    async def test_game_frame_and_post_handshake_cipher(self):
        # Simulate two endpoints with the same Bedrock session key and opposite counters.
        a, b = Peer(), Peer()
        client, server = RakNetTransport(a), RakNetTransport(b)
        await client.send(b"settings")
        self.assertEqual(a.sent[0][0], b"\xfe" + b"settings")
        await b.frames.put(a.sent[0][0])
        self.assertEqual(await server.recv(), b"settings")

        key = bytes(range(32))
        client.enable_encryption(key)
        server.enable_encryption(key)
        await client.send(b"login-finished")
        self.assertNotIn(b"login-finished", a.sent[-1][0])
        await b.frames.put(a.sent[-1][0])
        self.assertEqual(await server.recv(), b"login-finished")
        await server.send(b"spawn")
        await a.frames.put(b.sent[-1][0])
        self.assertEqual(await client.recv(), b"spawn")

    async def test_corrupted_ciphertext_is_rejected(self):
        a, b = Peer(), Peer()
        sender, receiver = RakNetTransport(a), RakNetTransport(b)
        key = bytes(range(32))
        sender.enable_encryption(key)
        receiver.enable_encryption(key)
        await sender.send(b"payload")
        modified = bytearray(a.sent[-1][0])
        modified[-1] ^= 1
        await b.frames.put(bytes(modified))
        with self.assertRaisesRegex(ConnectionError, "checksum"):
            await receiver.recv()
