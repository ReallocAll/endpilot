import unittest

from endpilot._movement_wire import InputKeys, encode_player_input
from endpilot.protocol import Protocol


class MovementWireVersions(unittest.TestCase):
    def packet(self, number, keys):
        protocol = Protocol(number)
        packet, _ = encode_player_input(
            protocol.binding, tick=7, rotation=(12.0, 34.0),
            next_pos=(1.0, 2.0, 3.0), delta=(0.1, 0.2, 0.3), keys=keys,
        )
        return protocol, protocol.decode(protocol.encode(packet))

    def test_roundtrip_at_schema_boundaries(self):
        for version in (428, 503, 527, 554, 567, 575, 618, 649, 662, 729, 748, 766, 819, 924, 2259):
            with self.subTest(version=version):
                protocol, packet = self.packet(version, InputKeys(
                    forward=True, forward_axis=1, sneaking=True, sneak_changed=True,
                    jump_down=True, jump_edge=True, starts_jump=True, supplied=True,
                ))
                self.assertEqual(packet.client_tick, 7)
                flags = packet.input_data
                members = protocol.binding.PlayerAuthInputPacket.InputData
                if version < 2168:
                    self.assertTrue(flags & (1 << int(members.UP)))
                    self.assertEqual(bool(flags & (1 << int(members.JUMP_CURRENT_RAW))), version >= 766)
                    self.assertEqual(bool(flags & (1 << int(members.VERTICAL_COLLISION))), version >= 729)
                else:
                    self.assertIn(members.JUMP_CURRENT_RAW, flags)
                    self.assertIn(members.VERTICAL_COLLISION, flags)
                self.assertEqual(hasattr(packet, 'analog_move_vector'), version >= 575)
                self.assertEqual(hasattr(packet, 'camera_orientation'), version >= 748)
                self.assertEqual(hasattr(packet, 'raw_move_vector'), version >= 766)

    def test_unsupported_flight_is_not_silently_sent(self):
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.packet(554, InputKeys(flight_switch=True))
        self.packet(618, InputKeys(flight_switch=True))


if __name__ == '__main__':
    unittest.main()
