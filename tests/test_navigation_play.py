"""PLAY provenance is an opt-in property of the original reader, not replay."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_action import OwnedNavigation, _goal_window
from endpilot._navigation_motion import DryFrame, compile_dry_resume
from endpilot._navigation_terrain import standing_box
from endpilot.navigation import XZGoal
from endpilot.compression import PacketConnection, _NavigationWireError
from endpilot.protocol import Protocol, RawPacket, read_batch, write_batch


class _Wire:
    def __init__(self, data):
        self.incoming=asyncio.Queue()
        self.incoming.put_nowait(data)

    async def recv(self):
        return await self.incoming.get()

    async def close(self):
        pass


class NavigationPlay(IsolatedAsyncioTestCase):
    async def test_expired_compilation_never_enters_retained_input_lane(self):
        loop = asyncio.get_running_loop()
        real_time = loop.time
        clock_offset = 0.
        start = (17,102,49)
        goal = XZGoal((17,46))
        terminal = DryFrame((0.,-90.),(17.504837,103.62000274658203,49.496796),(0.,0.,0.),0.)
        queries = _goal_window(start, goal)[-1]
        support = standing_box(start,(17,102,46)).support
        rows = {p:(3727763636 if p in support else 3690217760,None) for q in queries for p in q.owners}
        wire = SimpleNamespace(next_tick=75, definite_auth_tick=74, retired=False)
        wire.resume = lambda: None
        def retire():
            wire.retired = True
        wire.retire = retire
        sent = []

        async def send(packet, **_kwargs):
            # A free send lane need not yield to the timeout callback.
            sent.append(packet.client_tick)
            wire.definite_auth_tick = packet.client_tick
            wire.next_tick += 1

        def expire_after_compilation(*args, **kwargs):
            nonlocal clock_offset
            frames = compile_dry_resume(*args, **kwargs)
            self.assertEqual(len(frames),20)
            clock_offset = 2.
            return frames

        driver = OwnedNavigation.__new__(OwnedNavigation)
        driver.wire = wire
        driver.packets = SimpleNamespace(protocol=Protocol(2225),send=send)
        driver._retained = terminal, rows, None, real_time()-1.
        with patch.object(loop,"time",lambda:real_time()+clock_offset), patch(
            "endpilot._navigation_action.compile_dry_resume", side_effect=expire_after_compilation
        ):
            result = await driver.navigate(goal,ticks=20,timeout=1.)
        self.assertEqual((result.reason,result.frames,result.submission.disposition),
                         ("navigation_timeout",0,"not_started"))
        self.assertEqual(sent,[])
        self.assertEqual(wire.next_tick,75)
        self.assertTrue(wire.retired)

    async def test_same_payload_replay_is_not_an_original_reply(self):
        protocol=Protocol(2225)
        b=protocol.binding
        raw=protocol.encode(b.SetTimePacket(time=7))
        wire=_Wire(write_batch([raw,raw]))
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(wire,protocol,settings)
        self.addAsyncCleanup(packets.close)
        packets._track_original_play()
        packets._replay_before_receiving((raw,))
        observed=[]
        completed=asyncio.Event()

        def observe(item):
            observed.append((item,packets._original_play_order(item)))
            if len(observed)==3:
                completed.set()

        packets.subscribe_raw(observe)
        packets.start_receiving()
        await asyncio.wait_for(completed.wait(),1.)
        self.assertEqual(observed,[(raw,None),(raw,1),(raw,2)])
        self.assertEqual(packets._original_play_cut(),2)
        self.assertIsNone(packets._original_play_order(observed[-1][0]))
        with self.assertRaises(RuntimeError):
            packets._track_original_play()

    async def test_only_original_action_sends_terrain_once_and_consecutive_inputs(self):
        protocol=Protocol(2225)
        b=protocol.binding
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        wire=_Wire(write_batch([protocol.encode(b.SetTimePacket(time=1))]))
        sent=[]
        async def send(data):
            sent.append(data)
        wire.send=send
        packets=PacketConnection(wire,protocol,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        proof_ready=asyncio.Event()
        proofs=[]
        def observe(raw):
            if raw.header==b.SubChunkPacket.ID:
                ob=packets._original_play_proof(raw)
                if ob is not None:
                    proofs.append(ob)
                    proof_ready.set()
        packets.subscribe_raw(observe)
        packets.start_receiving()
        request=b.SubChunkRequestPacket()
        owner.begin((protocol.encode(request),),lambda:True)
        with self.assertRaises(RuntimeError):
            await packets.send(request,_before_send=lambda: self.fail("unowned callback ran"))
        await packets.send(request,_navigation_wire=owner)
        with self.assertRaises(RuntimeError):
            await packets.send(request,_navigation_wire=owner)
        wire.incoming.put_nowait(write_batch([protocol.encode(b.SubChunkPacket())]))
        await asyncio.wait_for(proof_ready.wait(),1.)
        current=True
        with self.assertRaisesRegex(RuntimeError,"original live terrain cut"):
            owner.admit_terrain(replace(proofs[0]),lambda:current)
        owner.admit_terrain(proofs[0],lambda:current)
        with self.assertRaises(RuntimeError):
            await packets.send(b.PlayerAuthInputPacket(client_tick=2),_navigation_wire=owner)
        async def foreign():
            with self.assertRaises(RuntimeError):
                await packets.send(b.PlayerAuthInputPacket(client_tick=1),_navigation_wire=owner)
        await asyncio.create_task(foreign())
        original=protocol.encode(b.PlayerAuthInputPacket(client_tick=1))
        mutated=protocol.encode(b.PlayerAuthInputPacket(client_tick=2))
        payload=bytearray(original.body)
        await packets.send(RawPacket(original.header,payload),_navigation_wire=owner,
                           _before_send=lambda:payload.__setitem__(slice(None),mutated.body))
        self.assertEqual(tuple(read_batch(sent[1])),(original,))
        await packets.send(b.SetTimePacket(time=8))
        current=False
        with self.assertRaises(RuntimeError):
            await packets.send(b.PlayerAuthInputPacket(client_tick=2),_navigation_wire=owner)
        self.assertTrue(owner.retired)
        self.assertEqual(len(sent),3)

    async def test_uncertain_link_entry_permanently_revokes_owned_writer(self):
        protocol=Protocol(2225)
        b=protocol.binding
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        wire=_Wire(write_batch([protocol.encode(b.SetTimePacket(time=1))]))
        entered=asyncio.Event()

        async def send(_data):
            entered.set()
            await asyncio.Event().wait()

        wire.send=send
        packets=PacketConnection(wire,protocol,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        packets.start_receiving()

        async def action():
            request=protocol.encode(b.SubChunkRequestPacket())
            owner.begin((request,),lambda:True)
            await packets.send(request,_navigation_wire=owner)

        worker=asyncio.create_task(action())
        await asyncio.wait_for(entered.wait(),1.)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertTrue(owner.retired)
        with self.assertRaises(RuntimeError):
            owner.begin((protocol.encode(b.SubChunkRequestPacket()),),lambda:True)

    async def test_mid_callback_claim_cannot_let_legacy_input_through(self):
        p=Protocol(2225)
        b=p.binding
        wire=_Wire(b"")
        sent=[]
        async def send(data):
            sent.append(data)
        wire.send=send
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(wire,p,settings)
        self.addAsyncCleanup(packets.close)
        with self.assertRaisesRegex(RuntimeError,"ownership changed"):
            await packets.send(b.PlayerAuthInputPacket(client_tick=1),
                               _before_send=packets._claim_navigation_wire)
        self.assertEqual(sent,[])

    async def test_reply_dequeued_after_request_from_earlier_batch_is_not_fresh(self):
        p=Protocol(2225)
        b=p.binding
        wire=_Wire(write_batch([p.encode(b.SetTimePacket(time=1)),p.encode(b.SubChunkPacket())]))
        async def send(_data):
            pass
        wire.send=send
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(wire,p,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        paused=asyncio.Event()
        released=asyncio.Event()
        observed=asyncio.Event()
        proofs=[]

        async def before_dispatch(raw):
            if raw.header==b.SetTimePacket.ID:
                paused.set()
                await released.wait()

        def observe(raw):
            if raw.header==b.SubChunkPacket.ID:
                proofs.append(packets._original_play_proof(raw))
                observed.set()

        packets.subscribe_raw(observe)
        packets.start_receiving(_before_dispatch=before_dispatch)
        await asyncio.wait_for(paused.wait(),1.)
        request=p.encode(b.SubChunkRequestPacket())
        owner.begin((request,),lambda:True)
        await packets.send(request,_navigation_wire=owner)
        released.set()
        await asyncio.wait_for(observed.wait(),1.)
        self.assertGreater(proofs[0].order,1)
        self.assertEqual(proofs[0].ingress,owner.request_cut)
        with self.assertRaisesRegex(RuntimeError,"original live terrain cut"):
            owner.admit_terrain(proofs[0],lambda:True)

    async def test_reentrant_terrain_binding_cannot_replace_a_consumed_cut(self):
        p=Protocol(2225)
        b=p.binding
        wire=_Wire(write_batch([p.encode(b.SetTimePacket(time=1))]))

        async def send(_data):
            pass

        wire.send=send
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(wire,p,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        ready=asyncio.get_running_loop().create_future()

        def observe(raw):
            if raw.header==b.SubChunkPacket.ID:
                ready.set_result(packets._original_play_proof(raw))

        packets.subscribe_raw(observe)
        packets.start_receiving()
        request=p.encode(b.SubChunkRequestPacket())
        owner.begin((request,),lambda:True)
        await packets.send(request,_navigation_wire=owner)
        wire.incoming.put_nowait(write_batch([p.encode(b.SubChunkPacket())]))
        proof=await asyncio.wait_for(ready,1.)

        def inner():
            return True

        def outer():
            owner.admit_terrain(proof,inner)
            return True

        with self.assertRaisesRegex(RuntimeError,"already consumed"):
            owner.admit_terrain(proof,outer)
        self.assertIs(owner.terrain_current,inner)

    async def test_dispatched_replay_blocks_input_even_after_it_leaves_queue(self):
        p=Protocol(2225)
        b=p.binding
        wire=_Wire(write_batch([p.encode(b.SetTimePacket(time=1))]))
        sent=[]
        paused=asyncio.Event()

        async def send(data):
            sent.extend(raw.header for raw in read_batch(data))

        async def before_dispatch(raw):
            if raw is replay:
                paused.set()
                await asyncio.Event().wait()

        wire.send=send
        replay=p.encode(b.SetTimePacket(time=2))
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(wire,p,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        ready=asyncio.get_running_loop().create_future()

        def observe(raw):
            if raw.header==b.SubChunkPacket.ID:
                ready.set_result(packets._original_play_proof(raw))

        packets.subscribe_raw(observe)
        packets.start_receiving(_before_dispatch=before_dispatch)
        request=p.encode(b.SubChunkRequestPacket())
        owner.begin((request,),lambda:True)
        await packets.send(request,_navigation_wire=owner)
        wire.incoming.put_nowait(write_batch([p.encode(b.SubChunkPacket())]))
        owner.admit_terrain(await asyncio.wait_for(ready,1.),lambda:True)
        packets._replay_before_receiving((replay,))
        wire.incoming.put_nowait(write_batch([p.encode(b.SetTimePacket(time=3))]))
        await asyncio.wait_for(paused.wait(),1.)
        self.assertFalse(packets._replayed)
        self.assertIsNone(packets._original_play_order(replay))
        with self.assertRaisesRegex(_NavigationWireError,"not yet applied") as blocked:
            await packets.send(b.PlayerAuthInputPacket(client_tick=1),_navigation_wire=owner)
        self.assertEqual(blocked.exception.code,"play_dispatch_pending")
        self.assertEqual(sent,[b.SubChunkRequestPacket.ID])
        self.assertTrue(owner.retired)

    async def test_one_definite_neutral_can_transfer_the_same_tick_lane(self):
        p=Protocol(2225)
        b=p.binding
        for revoke in (False,True):
            with self.subTest(revoke=revoke):
                link=_Wire(write_batch([]))
                sent=[]
                async def send(data):
                    sent.extend(read_batch(data))
                link.send=send
                settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
                packets=PacketConnection(link,p,settings)
                self.addAsyncCleanup(packets.close)
                owner=packets._claim_navigation_wire()
                ready=asyncio.get_running_loop().create_future()
                def observe(raw):
                    if raw.header==b.SubChunkPacket.ID:
                        ready.set_result(packets._original_play_proof(raw))
                live=True
                def current():
                    return live

                packets.subscribe_raw(observe)
                packets.start_receiving()
                request=p.encode(b.SubChunkRequestPacket())
                owner.begin((request,),current)
                await packets.send(request,_navigation_wire=owner)
                link.incoming.put_nowait(write_batch([p.encode(b.SubChunkPacket())]))
                owner.admit_terrain(await asyncio.wait_for(ready,1.),current)
                first=p.encode(b.PlayerAuthInputPacket(client_tick=1,move=b.Vec2(y=1.)))
                await packets.send(first,_navigation_wire=owner)
                self.assertFalse(owner.park(first))
                neutral=p.encode(b.PlayerAuthInputPacket(client_tick=2))
                self.assertFalse(owner.park(neutral))  # A predicted neutral does not release.
                await packets.send(neutral,_navigation_wire=owner)
                self.assertTrue(owner.park(neutral))
                self.assertIsNone(owner.task)
                live=not revoke

                async def follow():
                    if revoke:
                        with self.assertRaisesRegex(RuntimeError,"retained navigation scope"):
                            owner.resume()
                        return
                    owner.resume()
                    self.assertEqual((owner.next_tick,owner.read_count),(3,1))
                    with self.assertRaisesRegex(RuntimeError,"next registered"):
                        await packets.send(request,_navigation_wire=owner)
                    with self.assertRaisesRegex(RuntimeError,"not consecutive"):
                        await packets.send(neutral,_navigation_wire=owner)
                    third=p.encode(b.PlayerAuthInputPacket(client_tick=3))
                    await packets.send(third,_navigation_wire=owner)
                    self.assertFalse(owner.park(third))
                await asyncio.create_task(follow())
                self.assertEqual([row.header for row in sent],[175,144,144]+([] if revoke else [144]))
                with self.assertRaisesRegex(RuntimeError,"no retained"):
                    owner.resume()

    async def test_owned_lower_write_error_exposes_only_its_fixed_reason(self):
        p=Protocol(2225)
        b=p.binding
        link=_Wire(write_batch([]))
        attempted=[]
        async def send(data):
            attempted.extend(read_batch(data))
            raise RuntimeError("internal /tmp/private transport detail")
        link.send=send
        settings=b.NetworkSettingsPacket(compression_algorithm=b.PacketCompressionAlgorithm.NONE)
        packets=PacketConnection(link,p,settings)
        self.addAsyncCleanup(packets.close)
        owner=packets._claim_navigation_wire()
        packets.start_receiving()
        request=p.encode(b.SubChunkRequestPacket())
        owner.begin((request,),lambda:True)
        with self.assertRaises(_NavigationWireError) as problem:
            await packets.send(request,_navigation_wire=owner)
        self.assertEqual(problem.exception.code,"transport_write_uncertain")
        self.assertNotIn("/tmp",str(problem.exception))
        self.assertTrue(owner.retired)
        self.assertEqual(attempted,[request])
