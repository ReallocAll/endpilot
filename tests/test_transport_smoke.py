"""Joined Client through each real transport; the peer is an isolated localhost fixture."""

import asyncio
from hashlib import sha256
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import _endpilot_nethernet as nethernet
import raknet.asyncio
from aiortc import RTCIceGatherer
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from endpilot import Client
from endpilot.protocol import Protocol, read_batch, write_batch


class TransportSmoke(IsolatedAsyncioTestCase):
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

    async def test_raknet_connect_join_and_close(self):
        checked, closed = asyncio.Event(), asyncio.Event()
        async with asyncio.timeout(8), await raknet.asyncio.create_server(("127.0.0.1", 0)) as server:
            async def accept():
                async with await server.accept() as connection:
                    await self.peer(connection, checked=checked, closed=closed,
                                    disconnect=raknet.asyncio.ConnectionClosed, raknet_envelope=True)

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(accept())
                await self.check_join(lambda bot: bot.join_raknet(*server.local_address, timeout=4), checked)
                await closed.wait()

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
