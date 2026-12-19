"""Exercise terrain ownership through the real opt-in PacketConnection reader."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from uuid import UUID

from endpilot._navigation_live_terrain import LiveTerrain
from endpilot._navigation_opening import OriginalOpening
from endpilot._navigation_sections import SectionQuery
from endpilot.compression import PacketConnection
from endpilot.protocol import Protocol, read_batch, write_batch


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
        cut = None
        self.wire.begin((self.p.encode(self.request),),lambda:cut is not None and cut.current())
        await self.emit()
        with self.assertRaisesRegex(ValueError, "terrain_scope"):
            self.source.begin((self.query,), self.opening, self.wire)
        wait = asyncio.create_task(self.source.wait_announced((self.query,), self.opening))
        self.addAsyncCleanup(self._cancel, wait)
        self.column.client_request_sub_chunk_limit = 8  # section 4 needs limit >= 9.
        await self.emit(self.column)
        self.assertFalse(wait.done())
        self.column.client_request_sub_chunk_limit = 9
        await self.emit(self.column)
        await asyncio.wait_for(wait, 1.)
        cut = self.source.begin((self.query,), self.opening, self.wire)
        with self.assertRaisesRegex(ValueError, "terrain_scope"):
            self.source.begin((self.query,), self.opening, self.wire)
        await self.emit(self.reply)
        self.assertFalse(cut.ready.is_set())
        await self.packets.send(self.request, _navigation_wire=self.wire)
        await self.emit(self.reply)
        rows = cut.take(cut.current)
        self.assertEqual(rows[(-1, 64, 16)], (3690217760, None))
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
        self.wire.begin((self.p.encode(self.request),),lambda:True)
        await self.emit(self.b.MovePlayerPacket(player_id=8))
        await self.source.wait_announced((self.query,), self.opening)
        await self.emit(self.b.MovePlayerPacket(player_id=7))
        with self.assertRaisesRegex(ValueError, "navigation_pose_changed"):
            await self.source.wait_announced((self.query,), self.opening)
        with self.assertRaisesRegex(ValueError, "terrain_scope"):
            self.source.begin((self.query,), self.opening, self.wire)

    async def test_two_exact_reads_before_one_input_lane_or_first_edit_revokes(self):
        for change in (None,"edit","reply"):
            with self.subTest(change=change):
                await self.asyncSetUp()
                b,p=self.b,self.p
                other=SectionQuery(frozenset({(0,64,16)}))
                request=other.packet(p)
                reply=b.SubChunkPacket(center_pos=request.center_pos,sub_chunk_data=[
                    b.SubChunkPacket.SubChunkPacketData(
                        sub_chunk_pos_offset=request.sub_chunk_pos_offsets[0],
                        result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)])
                for packet in (self.publisher,self.column,b.LevelChunkPacket(
                        pos=b.ChunkPos(x=0,z=1),client_request_sub_chunk_limit=9)):
                    self.source.observe_join(p.encode(packet))
                self.packets.start_receiving()
                queries=(self.query,other)
                cut=None

                def current():
                    return cut is not None and cut.current()

                a,c=map(p.encode,(self.request,request))
                self.wire.begin((a,c),current)
                await self.source.wait_announced(queries,self.opening)
                with self.assertRaisesRegex(ValueError,"terrain_scope"):
                    self.source.begin((self.query,self.query),self.opening,self.wire)
                cut=self.source.begin(queries,self.opening,self.wire)
                with self.assertRaisesRegex(RuntimeError,"next registered"):
                    await self.packets.send(c,_navigation_wire=self.wire)
                await self.packets.send(a,_navigation_wire=self.wire)
                await self.emit(self.reply,reply)  # Early second reply shares the first batch.
                self.assertEqual(set(cut.take(current)),self.query.owners)
                await self.packets.send(c,_navigation_wire=self.wire)
                self.assertFalse(cut.ready.is_set())
                auth=b.PlayerAuthInputPacket(client_tick=1)
                with self.assertRaisesRegex(RuntimeError,"incomplete"):
                    await self.packets.send(auth,_navigation_wire=self.wire)
                if change is not None:
                    bad=b.UpdateBlockSyncedPacket(pos=b.BlockPos(x=-1,y=64,z=16)) if change=="edit" else self.reply
                    await self.emit(bad)
                    self.assertTrue(cut.ready.is_set())
                    self.assertFalse(cut.current())
                    with self.assertRaisesRegex(ValueError,r"terrain_(cell_changed|receipt_replaced)"):
                        cut.take(current)
                await self.emit(reply)
                if change is None:
                    self.assertEqual(set(cut.take(current)),other.owners)
                    await self.packets.send(auth,_navigation_wire=self.wire)
                self.assertEqual(
                    [raw for batch in self.link.sent for raw in read_batch(batch)],
                    [a,c,p.encode(auth)] if change is None else [a,c])

    async def test_resumed_owner_reads_one_cold_group_or_old_edit_revokes(self):
        for edited in (False,True):
            with self.subTest(edited=edited):
                await self.asyncSetUp()
                b,p=self.b,self.p
                other=SectionQuery(frozenset({(0,64,16)}))
                request=other.packet(p)
                reply=b.SubChunkPacket(center_pos=request.center_pos,sub_chunk_data=[
                    b.SubChunkPacket.SubChunkPacketData(
                        sub_chunk_pos_offset=request.sub_chunk_pos_offsets[0],
                        result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)])
                for packet in (self.publisher,self.column,b.LevelChunkPacket(
                        pos=b.ChunkPos(x=0,z=1),client_request_sub_chunk_limit=9)):
                    self.source.observe_join(p.encode(packet))
                self.packets.start_receiving()
                cut=None

                def current():
                    return cut is not None and cut.current()

                a,c=map(p.encode,(self.request,request))
                self.wire.begin((a,),current)
                cut=self.source.begin((self.query,),self.opening,self.wire)
                await self.packets.send(a,_navigation_wire=self.wire)
                await self.emit(self.reply)
                cut.take(current)
                first=p.encode(b.PlayerAuthInputPacket(client_tick=1))
                await self.packets.send(first,_navigation_wire=self.wire)
                self.assertTrue(self.wire.park(first))
                started=asyncio.Event()
                self.packets.subscribe_sent(lambda h: started.set() if h==175 else None)
                second=p.encode(b.PlayerAuthInputPacket(client_tick=2))

                async def resume():
                    self.wire.resume()
                    if edited:
                        with self.assertRaisesRegex(ValueError,"terrain_cell_changed"):
                            await cut.add_cold(other,self.opening)
                        return
                    self.assertEqual(set(await cut.add_cold(other,self.opening)),other.owners)
                    self.assertEqual((self.wire.read_count,self.wire.next_tick),(2,2))
                    with self.assertRaisesRegex(ValueError,"unsupported_resume_scope"):
                        await cut.add_cold(other,self.opening)
                    await self.packets.send(second,_navigation_wire=self.wire)

                worker=asyncio.create_task(resume())
                self.addAsyncCleanup(self._cancel,worker)
                await asyncio.wait_for(started.wait(),1.)
                if edited:
                    await self.emit(b.UpdateBlockSyncedPacket(pos=b.BlockPos(x=-1,y=64,z=16)))
                else:
                    await self.emit(reply)
                await asyncio.wait_for(worker,1.)
                self.assertEqual(
                    [raw for batch in self.link.sent for raw in read_batch(batch)],
                    [a,first,c] if edited else [a,first,c,second])

    @staticmethod
    async def _cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
