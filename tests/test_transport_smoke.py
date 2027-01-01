"""Joined Client through each real transport; the peer is an isolated localhost fixture."""

import asyncio
from hashlib import sha256
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import _endpilot_nethernet as nethernet
import _endpilot_nethernet.identity as identity
import raknet.asyncio
from aiortc import RTCIceGatherer
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from endpilot import Bot, Client
from endpilot.mcp_server import MCPPlayer
from endpilot.protocol import Protocol, read_batch, write_batch


class TransportSmoke(IsolatedAsyncioTestCase):
    def test_operator_key_encodings_share_verification_and_pin(self):
        key = ec.generate_private_key(ec.SECP384R1())
        signer = identity.IdentitySigner(key)
        sdp = "v=0\r\na=fingerprint:sha-256 AA:BB\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        _, original = identity.verify_server_identity(signer.sign(sdp))
        encoded = identity.encode_cpk(key.public_key())

        def answer(claim):
            with patch.object(identity, "encode_jwk", return_value=claim):
                return signer.sign(sdp)

        signed = answer(encoded)
        _, verified = identity.verify_server_identity(signed)
        self.assertEqual(verified.key_pin, original.key_pin)
        with self.assertRaisesRegex(identity.InvalidIdentity, "fingerprint signature"):
            identity.verify_server_identity(signed.replace("AA:BB", "AA:CC"))
        other = ec.generate_private_key(ec.SECP384R1())
        with self.assertRaisesRegex(identity.InvalidIdentity, "self-signature"):
            identity.verify_server_identity(answer(identity.encode_cpk(other.public_key())))
        for malformed in (encoded + "!", "invalid", {}, None):
            with self.assertRaises(identity.InvalidIdentity):
                identity.verify_server_identity(answer(malformed))

    async def peer(self, connection, *, closed, checked, disconnect, raknet_envelope=False, number=2225):
        protocol = Protocol(number)
        b = protocol.binding

        async def recv():
            frame = await connection.recv()
            if raknet_envelope:
                self.assertEqual(frame[:1], b"\xfe")
                frame = frame[1:]
            (packet,) = read_batch(frame)
            return protocol.decode(packet)

        async def send(*packets):
            batch = write_batch(map(protocol.encode, packets))
            await connection.send(b"\xfe" + batch if raknet_envelope else batch)

        try:
            request = await recv()
            self.assertIsInstance(request, b.RequestNetworkSettingsPacket)
            self.assertEqual(request.client_network_version, number)
            await send(b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE))
            login = await recv()
            self.assertIsInstance(login, b.LoginPacket)
            self.assertEqual(login.client_network_version, number)
            await send(b.StartGamePacket(runtime_id=13, entity_id=27, server_version="loopback-fixture"),
                       b.PlayStatusPacket(status=b.PlayStatus.PLAYER_SPAWN))
            while not isinstance(packet := await recv(), b.SetLocalPlayerAsInitializedPacket):
                pass
            self.assertEqual(packet.player_id, 13)
            checked.set()
            while True:
                await connection.recv()
        except disconnect:
            self.assertTrue(checked.is_set(), "client closed before completing the exchange")
            closed.set()

    async def check_join(self, join, checked, number=2225):
        bot = Client("TransportSmoke", protocol=number)
        try:
            await join(bot)
            await checked.wait()
            self.assertEqual(bot.reported_server_version, "loopback-fixture")
        finally:
            await bot.close()
        self.assertIsNone(bot.reported_server_version)

    async def raknet_exchange(self, server, number, action):
        checked, closed = asyncio.Event(), asyncio.Event()

        async def accept():
            async with await server.accept() as connection:
                await self.peer(connection, checked=checked, closed=closed, number=number,
                                disconnect=raknet.asyncio.ConnectionClosed, raknet_envelope=True)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(accept())
            await action(checked)
            await closed.wait()

    async def test_raknet_connect_join_and_close(self):
        cases = (
            (Bot("Automatic").client, b"MCPE;World;2225;1.26.70;", 2225),
            (Client("Pinned", protocol=2259), b"MCPE;World;2225;1.26.70;", 2259),
            (Client("Fallback"), b"missing", 2259),
        )
        for bot, advertisement, number in cases:
            async with asyncio.timeout(10), await raknet.asyncio.create_server(
                ("127.0.0.1", 0), offline_ping_response=advertisement,
            ) as server:
                async def join(checked):
                    try:
                        await bot.join_raknet(*server.local_address, timeout=6)
                        await checked.wait()
                        self.assertEqual(bot.protocol.number, number)
                        self.assertEqual(bot.reported_server_version, "loopback-fixture")
                    finally:
                        await bot.close()
                    self.assertIsNone(bot.reported_server_version)

                await self.raknet_exchange(server, number, join)

    async def test_mcp_reconnect_discovers_server_upgrade(self):
        player = MCPPlayer()
        async with asyncio.timeout(15), await raknet.asyncio.create_server(("127.0.0.1", 0)) as server:
            url = "raknet://%s:%d" % server.local_address
            for number in (2225, 2259):
                server.offline_ping_response = f"MCPE;World;{number};test;".encode()

                async def join(checked):
                    try:
                        result = await player.connect(url) if number == 2225 else await player.reconnect()
                        await checked.wait()
                        self.assertEqual(result["protocol"], number)
                        self.assertEqual((await player.get_session_status())["protocol"], number)
                    finally:
                        await player.disconnect()

                await self.raknet_exchange(server, number, join)
            server.offline_ping_response = b"MCPE;World;999999;test;"
            with self.assertRaisesRegex(RuntimeError, "unsupported Bedrock protocol 999999"):
                await player.reconnect()

    async def test_nethernet_connect_join_and_close(self):
        key = nethernet.generate_operator_key()
        der = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        pin = sha256(der).hexdigest()
        checked, closed = asyncio.Event(), asyncio.Event()

        async def accept(connection):
            await self.peer(connection, checked=checked, closed=closed,
                            disconnect=nethernet.ConnectionClosed, number=2259)

        with (patch("aioice.ice.get_host_addresses", return_value=["127.0.0.1"]),
              patch.object(RTCIceGatherer, "getDefaultIceServers", return_value=[])):
            async with asyncio.timeout(8), nethernet.serve(
                accept, host="127.0.0.1", port=0, lan_host="127.0.0.1", lan_port=0,
                identity_signer=nethernet.IdentitySigner(key),
            ) as server:
                url = f"http://127.0.0.1:{server.bound_port}"
                with self.assertRaises(nethernet.InvalidIdentity) as refused:
                    await self.check_join(
                        lambda bot: bot.join_nethernet(url, timeout=4, server_key_sha256="0" * 64),
                        checked, number=2259,
                    )
                self.assertEqual(refused.exception.join_failure.reason, "identity_verification")
                self.assertFalse(checked.is_set())
                for expected in (pin, None):
                    checked.clear()
                    closed.clear()
                    await self.check_join(
                        lambda bot: bot.join_nethernet(url, timeout=4, server_key_sha256=expected),
                        checked, number=2259,
                    )
                    await closed.wait()
