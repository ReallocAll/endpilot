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
