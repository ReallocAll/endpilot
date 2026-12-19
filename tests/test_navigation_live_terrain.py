"""Exercise terrain ownership through the real opt-in PacketConnection reader."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from uuid import UUID

from endpilot._navigation_live_terrain import LiveTerrain
from endpilot._navigation_opening import OriginalOpening
from endpilot._navigation_sections import SectionQuery
from endpilot.compression import PacketConnection
from endpilot.protocol import Protocol, write_batch


class Link:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []

    async def recv(self):
        return await self.incoming.get()

    async def send(self, payload):
        self.sent.append(payload)

    async def close(self):
        pass


class LiveTerrainTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p = Protocol(2225)
        self.b = self.p.binding
        self.link = Link()
        settings = self.b.NetworkSettingsPacket(compression_algorithm=self.b.PacketCompressionAlgorithm.NONE)
        self.packets = PacketConnection(self.link, self.p, settings)
        self.addAsyncCleanup(self.packets.close)
        self.wire = self.packets._claim_navigation_wire()
        self.source = LiveTerrain(self.packets)
        self.opening = OriginalOpening(self.packets, UUID(int=1), 7, 9, (-.5, 67., 16.5), (0., 0.), 1, 2)
        self.query = SectionQuery(frozenset({(-1, 64, 16), (-1, 65, 17)}))
        self.request = self.query.packet(self.p)
        self.column = self.b.LevelChunkPacket(pos=self.b.ChunkPos(x=-1, z=1),
                                             client_request_sub_chunk_limit=9)
        self.publisher = self.b.NetworkChunkPublisherUpdatePacket(
            position=self.b.BlockPos(x=-1, y=65, z=16), radius=32)
        self.reply = self.b.SubChunkPacket(center_pos=self.request.center_pos, sub_chunk_data=[
            self.b.SubChunkPacket.SubChunkPacketData(
                sub_chunk_pos_offset=self.request.sub_chunk_pos_offsets[0],
                result=self.b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)
        ])
        self.packets.subscribe_raw(self.source.observe_play)

    async def emit(self, *packets):
        """Wait until originals are fully dispatched without changing their order."""
        marker = self.b.SetTimePacket(time=41)
        event = asyncio.Event()
        stop = self.packets.subscribe_raw(
            lambda raw: event.set() if raw == self.p.encode(marker) else None)
        self.link.incoming.put_nowait(write_batch([self.p.encode(p) for p in (*packets, marker)]))
        try:
            await asyncio.wait_for(event.wait(), 1.)
        finally:
            stop()

    async def test_join_and_play_announcement_bind_only_one_original_live_cut(self):
        # Only the publisher was read by JOIN. The queued replay of #58 must
        # not establish permission, and the reader must wake a late real #58.
        self.source.observe_join(self.p.encode(self.publisher))
        self.packets._replay_before_receiving((self.p.encode(self.column),))
        self.packets.start_receiving()
        self.wire.begin()
        await self.emit()
        with self.assertRaisesRegex(ValueError, "terrain scope"):
            self.source.begin(self.query, self.opening, self.wire)
        wait = asyncio.create_task(self.source.wait_announced(self.query, self.opening))
        self.addAsyncCleanup(self._cancel, wait)
        self.column.client_request_sub_chunk_limit = 8  # section 4 needs limit >= 9.
        await self.emit(self.column)
        self.assertFalse(wait.done())
        self.column.client_request_sub_chunk_limit = 9
        await self.emit(self.column)
        await asyncio.wait_for(wait, 1.)
        cut = self.source.begin(self.query, self.opening, self.wire)
        with self.assertRaisesRegex(ValueError, "terrain scope"):
            self.source.begin(self.query, self.opening, self.wire)
        await self.emit(self.reply)
        self.assertFalse(cut.ready.is_set())
        await self.packets.send(self.request, _navigation_wire=self.wire)
        await self.emit(self.reply)
        rows, proof = cut.rows_and_proof
        self.assertEqual(rows[(-1, 64, 16)], (3690217760, None))
        self.wire.admit_terrain(proof, cut.current)
        # A secondary-layer synchronized edit outside the owners is unrelated.
        await self.emit(self.b.UpdateBlockSyncedPacket(pos=self.b.BlockPos(x=-1, y=65, z=16), layer=1))
        self.assertTrue(cut.current())
        await self.packets.send(self.b.PlayerAuthInputPacket(client_tick=1), _navigation_wire=self.wire)
        await self.emit(self.b.UpdateBlockSyncedPacket(pos=self.b.BlockPos(x=-1, y=65, z=17), layer=1))
        self.assertFalse(cut.current())
        with self.assertRaisesRegex(RuntimeError, "authority"):
            await self.packets.send(self.b.PlayerAuthInputPacket(client_tick=2), _navigation_wire=self.wire)

    async def test_own_post_join_pose_cannot_be_rebound_to_a_later_action(self):
        for packet in (self.publisher, self.column):
            self.source.observe_join(self.p.encode(packet))
        self.packets.start_receiving()
        self.wire.begin()
        await self.emit(self.b.MovePlayerPacket(player_id=8))
        await self.source.wait_announced(self.query, self.opening)
        await self.emit(self.b.MovePlayerPacket(player_id=7))
        with self.assertRaisesRegex(ValueError, "ready pose"):
            await self.source.wait_announced(self.query, self.opening)
        with self.assertRaisesRegex(ValueError, "terrain scope"):
            self.source.begin(self.query, self.opening, self.wire)

    @staticmethod
    async def _cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
