"""Exercise terrain ownership through the real opt-in PacketConnection reader."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import UUID

from endpilot import Bot, FootGoal, NavigationModeledArrival, NavigationResult, NavigationSubmission, NearXZGoal, XZGoal
from endpilot._navigation_action import OwnedNavigation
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

    async def test_rolling_one_supplement_needs_no_redundant_auth(self):
        b,p=self.b,self.p
        for packet in (self.publisher,self.column,b.LevelChunkPacket(
                pos=b.ChunkPos(x=0,z=1),client_request_sub_chunk_limit=9)):
            self.source.observe_join(p.encode(packet))
        self.packets.start_receiving()

        def current():
            return cut.current()

        self.wire.begin((p.encode(self.request),),current,rolling_frontier=True)
        cut=self.source.begin((self.query,),self.opening,self.wire,
                              project_detour=True,rolling_projection=True)
        await self.packets.send(self.request,_navigation_wire=self.wire)
        await self.emit(self.reply)
        cut.take(current)
        neutral=b.PlayerAuthInputPacket(client_tick=1)
        await self.packets.send(neutral,_navigation_wire=self.wire)
        marker=p.encode(neutral)
        base=SectionQuery(frozenset(((0,64,16),)))
        lower=SectionQuery(frozenset(((0,48,16),)),center_at_key=True)
        further=SectionQuery(frozenset(((0,32,16),)),center_at_key=True)
        send=self.link.send

        async def send_with_reply(payload):
            await send(payload)
            raw,=read_batch(payload)
            if raw.packet_id==175:
                q=p.decode(raw)
                reply=b.SubChunkPacket(center_pos=q.center_pos,sub_chunk_data=[
                    b.SubChunkPacket.SubChunkPacketData(sub_chunk_pos_offset=q.sub_chunk_pos_offsets[0],
                        result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR)
                ])
                self.link.incoming.put_nowait(write_batch([p.encode(reply)]))

        self.link.send=send_with_reply
        await cut.add_cold(base,self.opening,rolling_terminal=marker)
        with self.assertRaisesRegex(RuntimeError,"neutral frontier"):
            await cut.add_cold(lower,self.opening,rolling_terminal=marker)
        rows=await cut.add_cold(lower,self.opening,rolling_terminal=marker,lower_support=True)
        self.assertEqual(rows[(0,48,16)],(3690217760,None))
        with self.assertRaisesRegex(RuntimeError,"neutral frontier"):
            await cut.add_cold(further,self.opening,rolling_terminal=marker,lower_support=True)
        self.assertEqual((self.wire.next_tick,self.wire.read_count),(2,3))
        self.assertEqual([r.header for payload in self.link.sent for r in read_batch(payload)],
                         [175,144,175,175])

    async def test_motion_watch_narrows_only_the_current_admitted_cut(self):
        for boundary in ("terminal", "restored", "changed", "retired", "dirty"):
            with self.subTest(boundary=boundary):
                await self.asyncSetUp()
                for packet in (self.publisher, self.column):
                    self.source.observe_join(self.p.encode(packet))
                self.packets.start_receiving()
                cut = None

                def current():
                    return cut is not None and cut.current()

                self.wire.begin((self.p.encode(self.request),),current)
                cut = self.source.begin((self.query,),self.opening,self.wire)
                chosen = frozenset({(-1,64,16)})
                original = cut.owners
                await self.packets.send(self.request,_navigation_wire=self.wire)
                cut.watch_motion(chosen, may_park=boundary != 'terminal')
                self.assertEqual(cut.owners,original)
                await self.emit(self.reply)
                cut.watch_motion(chosen, may_park=boundary != 'terminal')
                self.assertEqual(cut.owners,original)  # Reply not yet admitted.
                cut.take(current)
                if boundary == "retired":
                    self.wire.retire()
                elif boundary == "dirty":
                    await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=-1,y=65,z=17)))
                cut.watch_motion(chosen, may_park=boundary != 'terminal')
                narrowed = boundary not in ("retired", "dirty")
                self.assertEqual(cut.owners, chosen if narrowed else original)
                if boundary == "dirty":
                    self.assertEqual(cut.reason,"terrain_cell_changed")
                if boundary == "changed":
                    await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=-1,y=65,z=17)))
                    self.assertTrue(cut.current())
                    self.assertFalse(cut.restore_park_watch())
                    self.assertFalse(cut.restore_park_watch())
                elif boundary == "restored":
                    self.assertTrue(cut.restore_park_watch())
                    self.assertEqual(cut.owners, original)
                    await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=-1,y=65,z=17)))
                    self.assertEqual(cut.reason,"terrain_cell_changed")

    async def test_optional_reply_owner_is_watched_only_after_promotion(self):
        for packet in (self.publisher, self.column):
            self.source.observe_join(self.p.encode(packet))
        self.packets.start_receiving()
        cut = None

        def current():
            return cut is not None and cut.current()

        self.wire.begin((self.p.encode(self.request),),current)
        cut=self.source.begin((self.query,),self.opening,self.wire,project_detour=True)
        await self.packets.send(self.request,_navigation_wire=self.wire)
        b=self.b
        dirty=(-1,64,18)
        added=(-1,64,19)
        await self.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1,y=64,z=18)),self.reply)
        projected,_=cut.projected_detour(cut.take(current))
        self.assertIsNone(projected.get(dirty))
        self.assertIsNone(projected.get((0,64,19)))  # No adjacent section.
        self.assertIsNone(projected.get((-1,66,19)))  # No wider height band.
        self.assertEqual(projected.get(added),(3690217760,None))
        self.assertNotIn(added,cut.owners)
        cut.promote_projection(projected)
        cut.release_projection()
        self.assertIn(added,cut.owners)
        self.assertIsNone(projected.get((-1,64,20)))
        await self.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1,y=64,z=18)))
        self.assertTrue(cut.current())
        await self.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1,y=64,z=19)))
        self.assertFalse(cut.current())

    async def test_projection_keeps_only_chosen_owners_and_rejects_chosen_edit(self):
        for changed in (False,True):
            with self.subTest(chosen_edit=changed):
                await self.asyncSetUp()
                for packet in (self.publisher,self.column):
                    self.source.observe_join(self.p.encode(packet))
                self.packets.start_receiving()
                self.wire.begin((self.p.encode(self.request),),lambda:True)
                cut=self.source.begin((self.query,),self.opening,self.wire,project_detour=True)
                await self.packets.send(self.request,_navigation_wire=self.wire)
                await self.emit(self.reply)
                projected,_=cut.projected_detour(cut.take(cut.current))
                selected,discarded=(-1,64,18),(-1,64,19)
                self.assertIsNotNone(projected.get(selected))
                self.assertIsNotNone(projected.get(discarded))
                dirty=selected if changed else discarded
                await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=dirty[0],y=dirty[1],z=dirty[2])))
                if changed:
                    with self.assertRaisesRegex(ValueError,"projected_terrain_unavailable"):
                        cut.promote_projection(projected,selected=frozenset({selected}))
                    self.assertEqual(cut.owners,self.query.owners)
                    continue
                retained=cut.promote_projection(projected,selected=frozenset({selected}))
                cut.release_projection()
                self.assertEqual(retained.keys(),self.query.owners|{selected})
                self.assertNotIn(discarded,retained)
                await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=-1,y=64,z=19)))
                self.assertTrue(cut.current())
                await self.emit(self.b.UpdateBlockPacket(pos=self.b.BlockPos(x=-1,y=64,z=18)))
                self.assertFalse(cut.current())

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
        for change in (None,"edit","reply","optional"):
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
                optional=frozenset({(-1,64,18)}) if change=="optional" else frozenset()
                queries=(SectionQuery(self.query.owners|optional),other)
                cut=None

                def current():
                    return cut is not None and cut.current()

                a,c=map(p.encode,(self.request,request))
                self.wire.begin((a,c),current)
                await self.source.wait_announced(queries,self.opening)
                with self.assertRaisesRegex(ValueError,"terrain_scope"):
                    self.source.begin((self.query,self.query),self.opening,self.wire)
                with self.assertRaisesRegex(ValueError,"terrain_scope"):
                    self.source.begin(queries,self.opening,self.wire,detour_owners=other.owners)
                cut=self.source.begin(queries,self.opening,self.wire,detour_owners=optional)
                with self.assertRaisesRegex(RuntimeError,"next registered"):
                    await self.packets.send(c,_navigation_wire=self.wire)
                await self.packets.send(a,_navigation_wire=self.wire)
                await self.emit(self.reply,reply)  # Early second reply shares the first batch.
                head_rows=cut.take(current)
                self.assertEqual(head_rows.keys(),self.query.owners|optional)
                self.assertEqual(cut.owners,self.query.owners|other.owners)
                if optional:
                    await self.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1,y=64,z=18)))
                    self.assertEqual(cut.detour_rows(head_rows).keys(),self.query.owners)
                await self.packets.send(c,_navigation_wire=self.wire)
                self.assertFalse(cut.ready.is_set())
                auth=b.PlayerAuthInputPacket(client_tick=1)
                with self.assertRaisesRegex(RuntimeError,"incomplete"):
                    await self.packets.send(auth,_navigation_wire=self.wire)
                if change in ("edit","reply"):
                    bad=b.UpdateBlockSyncedPacket(pos=b.BlockPos(x=-1,y=64,z=16)) if change=="edit" else self.reply
                    await self.emit(bad)
                    self.assertTrue(cut.ready.is_set())
                    self.assertFalse(cut.current())
                    with self.assertRaisesRegex(ValueError,r"terrain_(cell_changed|receipt_replaced)"):
                        cut.take(current)
                await self.emit(reply)
                if change in (None,"optional"):
                    self.assertEqual(set(cut.take(current)),other.owners)
                    await self.packets.send(auth,_navigation_wire=self.wire)
                self.assertEqual(
                    [raw for batch in self.link.sent for raw in read_batch(batch)],
                    [a,c,p.encode(auth)] if change in (None,"optional") else [a,c])

    async def test_optional_opening_tail_cannot_write_before_resolution(self):
        for decision in ("waive", "head edit", "expired tail"):
            with self.subTest(decision=decision):
                await self.asyncSetUp()
                b, p = self.b, self.p
                tail = SectionQuery(frozenset({(0, 64, 16)}))
                head_raw, tail_raw = map(p.encode, (self.request, tail.packet(p)))
                for packet in (self.publisher, self.column):
                    self.source.observe_join(p.encode(packet))
                self.packets.start_receiving()
                cut = None

                def current():
                    return cut is not None and cut.current()

                self.wire.begin((head_raw, tail_raw), current, optional_opening_tail=True)
                cut = self.source.begin((self.query,), self.opening, self.wire)
                await self.packets.send(head_raw, _navigation_wire=self.wire)
                with self.assertRaisesRegex(RuntimeError, "unentered"):
                    self.wire.resolve_opening_tail(tail_raw, use=False)
                await self.emit(self.reply)
                self.assertEqual(cut.take(current).keys(), self.query.owners)

                auth = p.encode(b.PlayerAuthInputPacket(client_tick=1))
                for raw, error in ((tail_raw, "next registered"), (auth, "incomplete")):
                    with self.assertRaisesRegex(RuntimeError, error):
                        await self.packets.send(raw, _navigation_wire=self.wire)
                expected = [head_raw]
                if decision == "waive":
                    with self.assertRaisesRegex(RuntimeError, "unentered"):
                        self.wire.resolve_opening_tail(head_raw, use=False)
                    self.wire.resolve_opening_tail(tail_raw, use=False)
                    with self.assertRaisesRegex(RuntimeError, "next registered"):
                        await self.packets.send(tail_raw, _navigation_wire=self.wire)
                    await self.packets.send(auth, _navigation_wire=self.wire)
                    self.assertFalse(self.wire.park(auth))
                    expected.append(auth)
                elif decision == "head edit":
                    await self.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=-1, y=64, z=16)))
                    with self.assertRaisesRegex(RuntimeError, "authority"):
                        self.wire.resolve_opening_tail(tail_raw, use=False)
                else:
                    column = p.encode(b.LevelChunkPacket(
                        pos=b.ChunkPos(x=0, z=1), client_request_sub_chunk_limit=9))
                    loop = asyncio.get_running_loop()
                    loop.call_soon(self.link.incoming.put_nowait, write_batch([column]))
                    async with asyncio.timeout(1.):
                        with self.assertRaises(TimeoutError):
                            await cut.add_cold(tail, self.opening, opening_tail=True, deadline=loop.time() - 1.)
                    self.assertEqual(cut.queries, (self.query,))
                self.assertEqual([raw for batch in self.link.sent for raw in read_batch(batch)], expected)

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


class OwnedSubmissionTest(IsolatedAsyncioTestCase):
    async def _connected_bot(self, fault=None, *, detour=None, requests=None, rise=False):
        p = Protocol(2225)
        b = p.binding
        link = Link()
        packets = PacketConnection(link, p, b.NetworkSettingsPacket(
            compression_algorithm=b.PacketCompressionAlgorithm.NONE))
        self.addAsyncCleanup(packets.close)
        terrain = LiveTerrain(packets)
        x = 1 if detour is not None else 5
        opening = OriginalOpening(packets, UUID(int=1), 7, 9, (x+.5, 71.62001037597656, 6.5), (0., 0.), 1, 2)
        session = SimpleNamespace(
            packets=packets, _navigation_opening=opening, _navigation_live_terrain=terrain,
            _navigation_controls=SimpleNamespace(observe=lambda *_: None, current=lambda: True),
            _end_state=SimpleNamespace(result=None), _dimensions=SimpleNamespace(active=None),
            player_id=7, player_unique_id=9,
        )
        state = SimpleNamespace(flight_authorization_revision=0, status_effects=lambda: (),
                                _ordinary_ground_controls=lambda: True)
        bot = Bot("SubmissionProof", protocol=2225)
        bot._movement = bot._blocks = object()
        for packet in (
            b.NetworkChunkPublisherUpdatePacket(position=b.BlockPos(x=5, y=70, z=6), radius=32),
            b.LevelChunkPacket(pos=b.ChunkPos(x=0, z=0), client_request_sub_chunk_limit=9),
        ):
            terrain.observe_join(p.encode(packet))
        bot._owned_navigation = OwnedNavigation(session, state, lambda: b.GameType.SURVIVAL)
        packets.start_receiving()
        # One runtime palette bit per block; the only solid layer is Y69.
        slab = bytes((9, 1, 4, 3)) + bytes.fromhex("20002000") * 128
        slab += bytes.fromhex("04bffbddc00497ddf69c04")  # hashed air, then grass_block
        if rise:
            slab = bytearray(slab)
            for column in range(16):
                for z in range(8,16):
                    pos = column*256 + z*16 + 6
                    slab[4+pos//8] |= 1 << (pos%8)
            if rise == "ring":
                for column,z in ((6,8),(6,9),(6,10),(7,9)):
                    pos = column*256 + z*16 + 7  # Block upper center and three adjacent stances.
                    slab[4+pos//8] |= 1 << (pos%8)
            slab = bytes(slab)
        if detour in ("blocked", "early", "with_reply", "late"):
            # Occupy one body cell in the direct corridor at (1,70,9).
            pos = x*256 + 9*16 + 6
            slab = bytearray(slab)
            slab[4+pos//8] |= 1 << (pos%8)
            slab = bytes(slab)
        if fault in ("sand", "sand_early", "sand_late"):
            # Y69..66 sand over Y65 sandstone, with Y65 outside the base query.
            slab = bytes((9, 1, 4, 5)) + bytes.fromhex("58050000") * 256
            slab += bytes.fromhex("06bffbddc004c6e59b840189a0f7bc0b")  # air, sand, sandstone
        backing = b.BlockPos(x=5, y=65, z=6)
        update = p.encode(b.UpdateBlockSyncedPacket(pos=backing, layer=1) if fault in (
            "sand_early", "sand_late", "unrelated_shadow") else
            b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=69, z=6)))
        if detour is not None:
            # Outer halo of the only available lateral lane, not on the
            # original cut. Going the other way needs an unrequested section.
            update = p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=3, y=70, z=9)))
        if fault in ("height_early", "height_late"):
            update = p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=5, y=73, z=9)))
        if fault == "ring_late":
            update = p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=7, y=73, z=9)))
        applied = asyncio.Event()
        packets.subscribe_raw(lambda raw: applied.set() if raw == update else None)
        auth = []
        deadlines = []
        original_timeout = asyncio.timeout

        def timeout(seconds):
            scope = original_timeout(seconds)
            deadlines.append(scope)
            return scope

        async def send(payload):
            (raw,) = read_batch(payload)
            q = p.decode(raw)
            if raw.packet_id == 175:
                if requests is not None:
                    requests.append(raw)
                entry = b.SubChunkPacket.SubChunkPacketData(
                    sub_chunk_pos_offset=q.sub_chunk_pos_offsets[0],
                    result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
                    serialized_sub_chunk=slab)
                if fault == "no_floor":
                    entry.result = b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR
                    entry.serialized_sub_chunk = None
                reply = p.encode(b.SubChunkPacket(center_pos=q.center_pos, sub_chunk_data=[entry]))
                prefix = [update] if fault in ("sand_early", "unrelated_shadow", "height_early") or detour == "early" else []
                suffix = [update] if detour == "with_reply" else []
                link.incoming.put_nowait(write_batch([*prefix,reply,*suffix]))
            elif raw.packet_id == 144:
                auth.append(q)
                if (fault in ("before_direction", "sand_late", "unrelated_shadow", "height_late", "ring_late")
                        or detour in ("late", "clear_dirty")) and q.client_tick == 4:
                    link.incoming.put_nowait(write_batch([update]))
                    await applied.wait()
                if q.client_tick == 5 and fault == "write_failed":
                    raise ConnectionError("after input entered")
                # This fixed route's compiled terminal neutral is tick 27.
                if q.client_tick == 27 and fault == "final_write_failed":
                    raise ConnectionError("after final neutral entered")
                if q.client_tick == 27 and fault == "deadline_after_final":
                    deadlines[-1].reschedule(asyncio.get_running_loop().time())
                if q.client_tick == 27 and fault == "reader_after_final":
                    reader = packets._reader_task
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
                if q.client_tick == 5 and fault == "write_timeout":
                    deadlines[-1].reschedule(asyncio.get_running_loop().time())
                    await asyncio.Future()

        link.send = send
        return bot, auth, timeout

    async def test_foreign_play_motion_before_first_action_does_not_invalidate_opening(self):
        for own_or_unknown in (None, 7, 0):
            with self.subTest(own_or_unknown=own_or_unknown):
                requests = []
                bot, auth, _ = await self._connected_bot(requests=requests)
                packets = bot._owned_navigation.packets
                p, b = packets.protocol, packets.protocol.binding
                actors = list(range(100, 133))
                if own_or_unknown is not None:
                    actors.append(own_or_unknown)
                motion = [p.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                    runtime_id=actor, new_position_x=2.5))) for actor in actors]
                marker = p.encode(b.SetTimePacket(time=41))
                dispatched = asyncio.Event()
                stop = packets.subscribe_raw(lambda raw: dispatched.set() if raw == marker else None)
                try:
                    packets.transport.incoming.put_nowait(write_batch([*motion, marker]))
                    await asyncio.wait_for(dispatched.wait(), 1.)
                finally:
                    stop()
                with patch("endpilot._navigation_action.TICK_PERIOD_NS", 0):
                    result = await bot.navigate(FootGoal((6,70,8)), ticks=80, timeout=1.)
                if own_or_unknown is None:
                    self.assertEqual(result.reason, "effect_unobserved")
                    self.assertEqual(result.submission, NavigationSubmission(4,"complete"))
                    self.assertEqual((len(requests), len(auth)), (1,27))
                else:
                    self.assertEqual(result.reason, "navigation_pose_changed")
                    self.assertEqual(result.submission, NavigationSubmission(0,"not_started"))
                    self.assertEqual((requests, auth), ([], []))

    async def test_receipt_distinguishes_absence_veto_uncertain_and_complete(self):
        for fault, expected, opening, entered in (
            ("no_floor", "not_started", 0, 0),
            ("before_direction", "aborted", 4, 4),
            ("write_failed", "uncertain", 4, 5),
            ("write_timeout", "uncertain", 4, 5),
            ("final_write_failed", "uncertain", 4, 27),
            ("reader_after_final", "complete", 4, 27),
            ("deadline_after_final", "complete", 4, 27),
            (None, "complete", 4, None),
        ):
            with self.subTest(fault=fault):
                bot, auth, timeout = await self._connected_bot(fault)
                if fault is None:
                    bot._containers = object()
                    with self.assertRaisesRegex(RuntimeError, "no current block-interaction pose"):
                        await bot.use_item_on((6,70,8))
                    self.assertEqual(auth, [])
                with (patch("endpilot._navigation_action.TICK_PERIOD_NS", 0),
                      patch("endpilot._navigation_action.asyncio.timeout", timeout)):
                    result = await bot.navigate(FootGoal((6,70,8)), ticks=80, timeout=1.)
                    self.assertEqual((result.status,result.stand_position), ("unknown", None))
                    self.assertEqual(result.submission, NavigationSubmission(opening,expected))
                    if fault is not None:
                        self.assertIsNone(result.modeled_arrival)
                    if expected == "complete":
                        self.assertEqual(result.frames,len(auth)-4)
                        terminal = auth[-1]
                        self.assertFalse(terminal.input_data)
                        self.assertFalse(any((terminal.pos_delta.x,terminal.pos_delta.y,terminal.pos_delta.z)))
                        self.assertTrue(all((v.x,v.y)==(0.,0.) for v in (
                            terminal.move,terminal.analog_move_vector,terminal.raw_move_vector)))
                        if fault in ("reader_after_final", "deadline_after_final"):
                            reason = "play_reader_unavailable" if fault == "reader_after_final" else "effect_unobserved"
                            self.assertEqual((result.reason,len(auth)), (reason,entered))
                            continue
                        self.assertEqual(result.reason,"effect_unobserved")
                        self.assertEqual(result.modeled_arrival, NavigationModeledArrival(
                            (terminal.pos.x, 70., terminal.pos.z), terminal.client_tick))
                        prior = len(auth)
                        with self.assertRaisesRegex(RuntimeError, "no current block-interaction pose"):
                            await bot.use_item_on((6,70,8))
                        self.assertEqual(len(auth), prior)
                        resumed = await bot.navigate(FootGoal((6,70,7)), ticks=80, timeout=1.)
                        self.assertEqual((resumed.status,resumed.reason,resumed.stand_position),
                                         ("unknown","effect_unobserved",None))
                        self.assertEqual(resumed.submission, NavigationSubmission(0,"complete"))
                        self.assertEqual([q.client_tick for q in auth],list(range(1,len(auth)+1)))
                        self.assertEqual(resumed.frames,len(auth)-prior)
                        self.assertEqual(resumed.modeled_arrival, NavigationModeledArrival(
                            (auth[-1].pos.x, 70., auth[-1].pos.z), auth[-1].client_tick))
                    else:
                        self.assertEqual((result.frames,len(auth)),
                                         (22 if fault == "final_write_failed" else 0,entered))
                        self.assertEqual(result.reason, {
                            "no_floor": "goal_stance_blocked_in_window", "before_direction": "terrain_cell_changed",
                            "write_failed": "transport_write_uncertain", "write_timeout": "navigation_timeout",
                            "final_write_failed": "transport_write_uncertain",
                        }[fault])
                        if entered == 5:
                            self.assertTrue(auth[4].input_data)
        self.assertIsNone(NavigationResult("reached",0).submission)
        self.assertIsNone(NavigationResult("reached",0).modeled_arrival)

    async def test_final_successful_write_preserves_original_reader_invalidation(self):
        for goal, terminal_tick, rise, resume in (
            (XZGoal((6,8)), 27, False, False),
            (FootGoal((6,70,8)), 27, False, False),
            (NearXZGoal((6,8),.3), 27, False, False),
            (XZGoal((5,9)), 39, True, False),
            (FootGoal((6,70,7)), 38, False, True),
        ):
            baseline = None
            for fault, reason in ((None, "effect_unobserved"),
                                  ("correction", "navigation_prediction_corrected"),
                                  ("terrain", "terrain_cell_changed"),
                                  ("life", "navigation_life_changed"),
                                  ("reader", "play_reader_unavailable"),
                                  ("authority", "effect_unobserved")):
                with self.subTest(goal=goal, fault=fault, rise=rise, resume=resume):
                    bot, auth, _ = await self._connected_bot(rise=rise)
                    packets = bot._owned_navigation.packets
                    link, p = packets.transport, packets.protocol
                    b = p.binding
                    original_send = link.send
                    tape = []

                    async def send(payload):
                        tape.append(payload)
                        await original_send(payload)
                        (raw,) = read_batch(payload)
                        if not fault or raw.packet_id != 144 or p.decode(raw).client_tick != terminal_tick:
                            return
                        if fault == "authority":
                            bot._owned_navigation.player_state.flight_authorization_revision += 1
                            return
                        if fault == "reader":
                            reader = packets._reader_task
                            reader.cancel()
                            await asyncio.gather(reader, return_exceptions=True)
                            return
                        update = p.encode({
                            "correction": b.CorrectPlayerMovePredictionPacket(),
                            "terrain": b.UpdateBlockPacket(pos=b.BlockPos(x=5,y=69,z=6)),
                            "life": b.DeathInfoPacket(),
                        }[fault])
                        applied = asyncio.Event()
                        unsubscribe = packets.subscribe_raw(lambda raw: applied.set() if raw == update else None)
                        try:
                            link.incoming.put_nowait(write_batch([update]))
                            await asyncio.wait_for(applied.wait(), 1.)
                        finally:
                            unsubscribe()

                    link.send = send
                    with patch("endpilot._navigation_action.TICK_PERIOD_NS", 0):
                        if resume:
                            first = await bot.navigate(FootGoal((6,70,8)), ticks=80, timeout=1.)
                            self.assertEqual(first.reason, "effect_unobserved")
                        result = await bot.navigate(goal, ticks=80, timeout=1.)
                    self.assertEqual(auth[-1].client_tick, terminal_tick)
                    self.assertEqual((result.status, result.reason, result.stand_position),
                                     ("unknown", reason, None))
                    self.assertEqual(result.submission, NavigationSubmission(0 if resume else 4, "complete"))
                    if fault:
                        self.assertEqual(tape, baseline)
                        self.assertIsNone(bot._owned_navigation._retained)
                        self.assertIsNone(result.modeled_arrival)
                    else:
                        baseline = tape
                        self.assertEqual(result.modeled_arrival, NavigationModeledArrival(
                            (auth[-1].pos.x, 71. if rise else 70., auth[-1].pos.z), terminal_tick))

    async def test_same_section_detour_watches_its_fringe_only_when_used(self):
        p = Protocol(2225)
        goal = FootGoal((1,70,11))
        expected_request = SectionQuery(frozenset({(1,70,6)})).packet(p)
        traces = {}
        for case,reason,disposition in (
            ("clear", "effect_unobserved", "complete"),
            ("clear_dirty", "effect_unobserved", "complete"),
            ("blocked", "effect_unobserved", "complete"),
            ("early", "geometry_unproven", "not_started"),
            ("with_reply", "geometry_unproven", "not_started"),
            ("late", "terrain_cell_changed", "aborted"),
        ):
            with self.subTest(case=case):
                requests = []
                bot,auth,_ = await self._connected_bot(detour=case,requests=requests)
                with patch("endpilot._navigation_action.TICK_PERIOD_NS",0):
                    result = await bot.navigate(goal,ticks=80,timeout=1.)
                self.assertEqual(requests,[p.encode(expected_request)])
                self.assertEqual((result.status,result.reason,result.stand_position),("unknown",reason,None))
                opening = 0 if disposition == "not_started" else 4
                self.assertEqual(result.submission,NavigationSubmission(opening,disposition))
                traces[case] = [p.encode(packet) for packet in auth]
                if case == "blocked":
                    self.assertTrue(any(packet.pos.x>2 for packet in auth))
                elif case.startswith("clear"):
                    self.assertTrue(all(packet.pos.x==1.5 for packet in auth))
                else:
                    self.assertEqual(len(auth),opening)
        self.assertEqual(traces["clear"],traces["clear_dirty"])
        self.assertEqual(traces["blocked"][:4],traces["late"])

    async def test_near_height_uses_the_point_tape_only_when_the_plane_is_blocked(self):
        p = Protocol(2225)
        near = NearXZGoal((5,9),1.25)
        traces, terrain_requests = {}, {}
        for name, goal, rise, fault, expected in (
            ("point", XZGoal(near.position), True, None, "effect_unobserved"),
            ("near", near, True, None, "effect_unobserved"),
            ("ring_dirty", near, True, "ring_late", "effect_unobserved"),
            ("early", near, True, "height_early", "geometry_unproven"),
            ("late", near, True, "height_late", "terrain_cell_changed"),
            ("flat", near, False, None, "effect_unobserved"),
            ("flat_dirty", near, False, "height_early", "effect_unobserved"),
        ):
            with self.subTest(name=name):
                requests = terrain_requests[name] = []
                bot,auth,_ = await self._connected_bot(fault=fault, rise=rise, requests=requests)
                with patch("endpilot._navigation_action.TICK_PERIOD_NS",0):
                    result = await bot.navigate(goal,ticks=80,timeout=1.)
                self.assertEqual((result.status,result.reason,result.stand_position),("unknown",expected,None))
                traces[name] = [p.encode(packet) for packet in auth]
                if name == "near":
                    self.assertAlmostEqual(auth[-1].pos.y,72.62,places=4)
        self.assertEqual(traces["point"],traces["near"])
        self.assertEqual(traces["near"],traces["ring_dirty"])
        self.assertEqual(traces["flat"],traces["flat_dirty"])
        self.assertEqual(traces["early"],[])
        self.assertEqual(traces["late"],traces["near"][:4])
        self.assertTrue(all(requests==terrain_requests["near"] for requests in terrain_requests.values()))
        self.assertEqual(len(terrain_requests["near"]),1)

    async def test_near_goal_can_use_a_second_proved_route_within_the_same_frame_budget(self):
        goal = NearXZGoal((9, 12), .65)
        traces = {}
        for budget, expected, count, first_heading in (
            (59, "effect_unobserved", 59, 0.),
            (58, "effect_unobserved", 58, -90.),
            (57, "input_budget", 0, None),
        ):
            with self.subTest(budget=budget):
                requests = traces[budget] = []
                bot, auth, _ = await self._connected_bot(requests=requests)
                with patch("endpilot._navigation_action.TICK_PERIOD_NS", 0):
                    result = await bot.navigate(goal, ticks=budget, timeout=1.)
                self.assertEqual((result.status,result.reason,result.stand_position),("unknown",expected,None))
                self.assertEqual(len(auth),count)
                self.assertEqual(result.submission,NavigationSubmission(4,"complete") if count
                                 else NavigationSubmission(0,"not_started"))
                if count:
                    self.assertEqual(auth[4].rot.x,0.)
                    self.assertEqual(auth[4].rot.y,first_heading)
                    self.assertAlmostEqual(auth[-1].pos.x,9.5,delta=.12)
                    self.assertAlmostEqual(auth[-1].pos.z,12.5,delta=.12)
        self.assertEqual(len(traces[59]),1)
        self.assertEqual(traces[59],traces[58])
        self.assertEqual(traces[59],traces[57])

    async def test_near_projects_only_the_same_signed_reply_and_watches_the_chosen_detour(self):
        goal = NearXZGoal((1, 11), .3)
        requests = []
        for mode,reason,disposition in (
            ("blocked", "effect_unobserved", "complete"),
            ("late", "terrain_cell_changed", "aborted"),
        ):
            with self.subTest(mode=mode):
                trace=[]
                bot,auth,_=await self._connected_bot(detour=mode,requests=trace)
                with patch("endpilot._navigation_action.TICK_PERIOD_NS",0):
                    result=await bot.navigate(goal,ticks=80,timeout=1.)
                self.assertEqual((result.status,result.reason,result.stand_position),("unknown",reason,None))
                self.assertEqual(result.submission,NavigationSubmission(4,disposition))
                requests.append(trace)
                if mode=="blocked":
                    self.assertTrue(any(packet.pos.x>2 for packet in auth))
                    self.assertAlmostEqual(auth[-1].pos.x,1.5,delta=.12)
                    self.assertAlmostEqual(auth[-1].pos.z,11.5,delta=.12)
                else:
                    self.assertEqual(len(auth),4)
        self.assertEqual(len(requests[0]),1)
        self.assertEqual(requests[0],requests[1])

    async def test_near_height_can_stop_off_center_when_the_center_is_blocked(self):
        p = Protocol(2225)
        requests = []
        bot, auth, _ = await self._connected_bot(rise="ring",requests=requests)
        with patch("endpilot._navigation_action.TICK_PERIOD_NS",0):
            result = await bot.navigate(NearXZGoal((6,9),1.25),ticks=80,timeout=1.)
        self.assertEqual((result.status,result.reason,result.stand_position),("unknown","effect_unobserved",None))
        self.assertEqual(len(requests),1)
        self.assertEqual(requests[0],p.encode(SectionQuery(frozenset({(5,70,6)})).packet(p)))
        self.assertAlmostEqual(auth[-1].pos.y,72.62,places=4)
        self.assertAlmostEqual(auth[-1].pos.x,5.5,delta=.12)
        self.assertAlmostEqual(auth[-1].pos.z,9.5,delta=.12)

    async def test_real_reader_watches_only_proved_backing_for_fresh_xz(self):
        traces = {}
        for fault, expected in (
            (None,"effect_unobserved"), ("unrelated_shadow","effect_unobserved"),
            ("sand","effect_unobserved"), ("sand_early","geometry_unproven"),
            ("sand_late","terrain_cell_changed"),
        ):
            with self.subTest(fault=fault):
                bot,auth,_=await self._connected_bot(fault)
                with patch("endpilot._navigation_action.TICK_PERIOD_NS",0):
                    result=await bot.navigate(XZGoal((6,8)),ticks=80,timeout=1.)
                self.assertEqual((result.reason,result.stand_position),(expected,None))
                self.assertEqual(result.submission.disposition,{
                    "effect_unobserved":"complete","geometry_unproven":"not_started",
                    "terrain_cell_changed":"aborted",
                }[expected])
                if fault=="sand_early":
                    self.assertFalse(auth)
                if fault=="sand_late":
                    self.assertEqual(len(auth),4)
                    self.assertFalse(any(a.input_data for a in auth))
                traces[fault]=[Protocol(2225).encode(a) for a in auth]
        self.assertEqual(traces[None],traces["unrelated_shadow"])
        self.assertEqual(traces[None],traces["sand"])
