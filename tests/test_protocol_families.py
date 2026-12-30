"""Offline codec coverage for the releases listed by bedrock-protocol 0.5.2."""

import unittest

from bedrock_protocol import ProtocolVersion

from endpilot.protocol import Protocol, RawPacket, read_batch, write_batch


_RELEASE_PROTOCOLS = tuple(version.protocol for version in ProtocolVersion.SUPPORTED_VERSIONS)


class ProtocolFamiliesTest(unittest.TestCase):
    def test_release_packets_round_trip_with_the_network_protocol(self):
        for number in _RELEASE_PROTOCOLS:
            with self.subTest(number=number):
                protocol = Protocol(number)
                self.assertEqual(protocol.number, number)
                login = protocol.binding.LoginPacket(
                    client_network_version=protocol.number,
                    connection_request=b"fixture",
                )
                time = protocol.binding.SetTimePacket(time=42)
                batch = write_batch([protocol.encode(login), protocol.encode(time)])
                frames = list(read_batch(batch))
                self.assertEqual(frames, [
                    RawPacket(1, number.to_bytes(4, "big") + b"\x07fixture"),
                    RawPacket(10, b"\x54"),
                ])
                self.assertEqual([protocol.decode(frame) for frame in frames], [login, time])

    def test_registered_packet_types_keep_their_ids_and_bytes(self):
        for number in _RELEASE_PROTOCOLS:
            protocol = Protocol(number)
            for packet_id, packet_type in protocol.binding.packets.items():
                with self.subTest(number=number, packet=packet_type.__name__):
                    self.assertIs(getattr(protocol.binding, packet_type.__name__), packet_type)
                    raw = protocol.encode(packet_type())
                    self.assertEqual(raw.packet_id, packet_id)
                    frame, = read_batch(write_batch([raw]))
                    decoded = protocol.decode(frame)
                    self.assertIs(type(decoded), packet_type)
                    self.assertEqual(protocol.encode(decoded), raw)

    def test_hotfix_releases_use_the_upstream_codec_family(self):
        for number, codec in ((545, 544), (860, 859), (2169, 2168)):
            with self.subTest(number=number):
                self.assertEqual(Protocol(number).binding.VERSION, codec)

    def test_unlisted_numbers_do_not_inherit_an_adjacent_codec(self):
        for number in (546, 861, 2170):
            with self.subTest(number=number), self.assertRaises(ModuleNotFoundError) as error:
                Protocol(number)
            self.assertEqual(error.exception.name, f"bedrock_protocol.v{number}")
