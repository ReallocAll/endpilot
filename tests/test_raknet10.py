"""Bounded, localhost-only checks for the revision 10 transport owner."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pyrak import RakPeer, RELIABLE_ORDERED, UserMessage

from endpilot.transport.raknet import connect


class LegacyRakNet(IsolatedAsyncioTestCase):
    async def test_revision_ten_ordered_envelope_and_cross_task_close(self):
        async with asyncio.timeout(6), RakPeer(
            max_incoming_connections=1, protocol_versions=10, max_local_addresses=20,
        ) as server:
            host, port = await server.listen(("127.0.0.1", 0))
            self.addCleanup(server._receive_stream.close)
            transport = await connect(host, port, _protocol=545)
            try:
                for data in (b"one", b"x" * 5000):
                    await transport.send(data)
                    while True:
                        incoming = await server.receive()
                        if isinstance(incoming.message, UserMessage):
                            break
                    self.assertEqual(incoming.message.id, 0xfe)
                    self.assertEqual(incoming.message.payload, data)
                    await server.send(incoming.address, b"\xfe" + data, RELIABLE_ORDERED, channel=0)
                    self.assertEqual(await transport.recv(), data)
            finally:
                await asyncio.create_task(transport.close())

    async def test_cancelling_a_dial_ends_the_owner_and_releases_the_socket(self):
        entered = asyncio.Event()
        peers = []

        async def stall(peer, address, family):
            peers.append(peer)
            await peer.listen(("127.0.0.1", 0))
            entered.set()
            await asyncio.Event().wait()

        async with asyncio.timeout(4):
            with patch.object(RakPeer, "connect", stall):
                dial = asyncio.create_task(connect("127.0.0.1", 19132, _protocol=422))
                await entered.wait()
                dial.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await dial
            self.assertFalse(peers[0].started)
            self.assertEqual(peers[0].addresses, [])
