"""PLAY provenance is an opt-in property of the original reader, not replay."""
import asyncio
from unittest import IsolatedAsyncioTestCase

from endpilot.compression import PacketConnection
from endpilot.protocol import Protocol, write_batch


class _Wire:
    def __init__(self, data):
        self.incoming=asyncio.Queue()
        self.incoming.put_nowait(data)

    async def recv(self):
        return await self.incoming.get()

    async def close(self):
        pass


class NavigationPlay(IsolatedAsyncioTestCase):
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
        owner.begin()
        request=b.SubChunkRequestPacket()
        with self.assertRaises(RuntimeError):
            await packets.send(request,_before_send=lambda: self.fail("unowned callback ran"))
        await packets.send(request,_navigation_wire=owner)
        with self.assertRaises(RuntimeError):
            await packets.send(request,_navigation_wire=owner)
        wire.incoming.put_nowait(write_batch([protocol.encode(b.SubChunkPacket())]))
        await asyncio.wait_for(proof_ready.wait(),1.)
        current=True
        owner.admit_terrain(proofs[0],lambda:current)
        with self.assertRaises(RuntimeError):
            await packets.send(b.PlayerAuthInputPacket(client_tick=2),_navigation_wire=owner)
        async def foreign():
            with self.assertRaises(RuntimeError):
                await packets.send(b.PlayerAuthInputPacket(client_tick=1),_navigation_wire=owner)
        await asyncio.create_task(foreign())
        await packets.send(b.PlayerAuthInputPacket(client_tick=1),_navigation_wire=owner)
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
            owner.begin()
            await packets.send(b.SubChunkRequestPacket(),_navigation_wire=owner)

        worker=asyncio.create_task(action())
        await asyncio.wait_for(entered.wait(),1.)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertTrue(owner.retired)
        with self.assertRaises(RuntimeError):
            owner.begin()
