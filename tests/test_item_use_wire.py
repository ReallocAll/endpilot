"""Exercise the two distinct item-use layouts across the native codecs."""

import unittest

from endpilot._item_use_wire import item_use_packet
from endpilot._movement_wire import InputKeys, encode_player_input
from endpilot.protocol import Protocol
from test_feedback_protocols import RELEASES


class ItemUseWire(unittest.TestCase):
    def test_block_interaction_with_and_without_movement(self):
        for number in RELEASES:
            for packed in ((True, False) if number >= 428 else (False,)):
                with self.subTest(number=number, packed=packed):
                    protocol = Protocol(number)
                    b = protocol.binding
                    if number < 431:
                        item = b.SerializedNetworkItemStackDescriptor()
                    else:
                        item = b.SerializedNetworkItemStackDescriptor(id=4, stack_size=3, net_id_variant=13)
                    packet = item_use_packet(
                        b, "PLACE", position=(-3, 71, 6), face=1, slot=2, item=item, packed=packed,
                        origin=(-2.5, 72., 6.), click=(.5, 1., .5), target=3727763636,
                    )
                    if packed:
                        packet, _ = encode_player_input(
                            b, tick=3, rotation=(0., 0.), next_pos=(-2.5, 72., 6.), delta=(0., 0., 0.),
                            keys=InputKeys(), item_use_transaction=packet,
                            block_actions=(("START_DESTROY_BLOCK", (-3, 71, 6), 1),),
                        )
                    result = protocol.decode(protocol.encode(packet))
                    if packed:
                        use = result.item_use_transaction.transaction
                        self.assertEqual(result.player_block_actions[0].pos.x, -3)
                    else:
                        use = result.transaction if number < 1001 else result.variant_transaction
                    self.assertEqual((use.pos.x, use.pos.y, use.pos.z), (-3, 71, 6))
                    self.assertEqual(use.action_type.name, "PLACE")
                    if number >= 340:
                        self.assertEqual(use.target_block_id, 3727763636)
                    self.assertEqual(use.item.id, item.id)
                    if number >= 431:
                        self.assertEqual(use.item.stack_size, 3)
                    self.assertEqual(hasattr(use, "hand"), number >= 2193)
