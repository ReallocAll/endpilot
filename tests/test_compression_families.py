"""Check wire batches across the login and compression transitions."""

import unittest
import zlib

from cramjam import snappy
from bedrock_protocol import ProtocolVersion

from endpilot._movement_wire import InputKeys, encode_player_input

from endpilot.compression import PacketConnection
from endpilot.login import request_network_settings
from endpilot.protocol import Protocol, write_batch


class _Link:
    def __init__(self, *incoming):
        self.incoming = iter(incoming)
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return next(self.incoming)


class CompressionFamiliesTest(unittest.IsolatedAsyncioTestCase):
    async def test_direct_login_uses_unmarked_raw_deflate(self):
        protocol = Protocol(545)
        login = protocol.binding.LoginPacket(client_network_version=545, connection_request=b"fixture")
        status = protocol.binding.PlayStatusPacket()
        incoming = write_batch([protocol.encode(status)])
        link = _Link(zlib.compress(incoming, wbits=-15))

        settings = await request_network_settings(link, protocol)
        self.assertEqual(link.sent, [])
        packets = PacketConnection(link, protocol, settings)
        await packets.send(login)

        self.assertEqual(zlib.decompress(link.sent[0], wbits=-15), write_batch([protocol.encode(login)]))
        self.assertEqual(await packets.recv(), status)

    async def test_walk_frame_and_receipt_match_the_wire(self):
        for version in ProtocolVersion.SUPPORTED_VERSIONS:
            if version.protocol < 407:
                continue
            with self.subTest(protocol=version.protocol):
                protocol = Protocol(version.protocol)
                packet, _ = encode_player_input(
                    protocol.binding, tick=12, rotation=(0., 0.), next_pos=(2., 68., 4.),
                    delta=(0., 0., .1), keys=InputKeys(forward=True, forward_axis=1.),
                )
                link = _Link()
                packets = PacketConnection(link, protocol, None)
                reports = []
                packets._subscribe_movement_inputs(reports.append)
                await packets.send(packet)
                decoded = protocol.decode(protocol.encode(packet))
                self.assertEqual(decoded.move.y, 1.)
                if version.protocol < 419:
                    self.assertFalse(hasattr(decoded, "client_tick"))
                    self.assertEqual(reports, [])
                else:
                    self.assertEqual(reports[0].client_tick, 12)
                    self.assertIn("UP", reports[0].input_flags)

    async def test_negotiated_compression_gains_selector_at_649(self):
        for number in (554, 630, 649):
            with self.subTest(number=number):
                protocol = Protocol(number)
                settings = protocol.binding.NetworkSettingsPacket(compression_algorithm=1, compression_threshold=512)
                packet = protocol.binding.SetTimePacket(time=42)
                batch = write_batch([protocol.encode(packet)])
                wire_batch = b"\xff" + batch if number == 649 else snappy.compress_raw(batch)
                link = _Link(write_batch([protocol.encode(settings)]), wire_batch)
                negotiated = await request_network_settings(link, protocol)

                request = protocol.binding.RequestNetworkSettingsPacket(client_network_version=number)
                self.assertEqual(link.sent, [write_batch([protocol.encode(request)])])
                self.assertEqual(negotiated, settings)
                packets = PacketConnection(link, protocol, negotiated)
                await packets.send(packet)

                self.assertEqual(link.sent[1:], [wire_batch])
                self.assertEqual(await packets.recv(), packet)
