"""Both public protocol paths use real observed terrain and encoded motion."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from native_ground import put_block, forget_block
from endpilot import Client
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel


class PublicApproach(IsolatedAsyncioTestCase):
    async def test_approach_observed_block_and_reject_unknown_target(self):
        for version in (2225, 2259):
            for known in (True, False):
                with self.subTest(version=version, known=known):
                    actor, blocks = RegionNativeModel().fixture(version)
                    bot = Client("Approach", protocol=version)
                    bot._live.movement, bot._live.blocks = actor, blocks
                    target = (4, 66, 0)
                    p = actor.packets.protocol
                    if known:
                        put_block(blocks, (*target,0), _hashes_for_name("minecraft:stone", protocol=version)[0])
                    else:
                        forget_block(blocks, (*target,0))
                    packets = []
                    async def send(packet, before_send=None):
                        if before_send:
                            before_send()
                        packets.append(p.decode(p.encode(packet)))
                    with patch.object(actor, "_send_typed_input", side_effect=send):
                        result = await bot.approach_block(target, search_radius=8, vertical_radius=0, ticks=100)
                    moving = [q for q in packets if max(abs(q.move.x), abs(q.move.y)) > .001]
                    if known:
                        self.assertEqual(result.status, "reached")
                        self.assertGreater(len(moving), 0)
                        self.assertEqual(sum(abs(a-b) for a,b in zip(result.stand_position,target)), 1)
                        self.assertIsNotNone(result.face)
                        self.assertFalse(result.navigation_result.input_release_unconfirmed)
                        self.assertLessEqual(result.navigation_result.budget_ticks_charged, 100)
                    else:
                        self.assertNotEqual(result.status, "reached")
                        self.assertIsNone(result.face)
                        self.assertIsNone(result.stand_position)
