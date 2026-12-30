"""Dry canopy support is observation-dependent, including the whole footprint."""
import unittest

from endpilot import Client
from endpilot.block_data import _hashes_for_name, _state_lookup
from native_ground import RegionNativeModel, forget_block, put_block


class CanopySupport(unittest.TestCase):
    def fixture(self, protocol):
        actor, blocks = RegionNativeModel().fixture(protocol=protocol)
        bot = Client('Canopy', protocol=protocol)
        bot._live.movement, bot._live.blocks = actor, blocks
        if protocol == 2225:
            # Exercise indexed runtime IDs on 2225. The new dry-only data is
            # specifically a palette-index contract, not just a hashed lookup.
            blocks.hashed_runtime_ids = False
            index = lambda name: _state_lookup()[1]['minecraft:' + name][0]
            for x in range(-2, 4):
                for z in range(-2, 3):
                    for y in range(64, 69):
                        primary = index('stone') if y == 64 else index('air')
                        put_block(blocks, (x,y,z,0), primary)
                        put_block(blocks, (x,y,z,1), index('air'))
            leaf = index('dark_oak_leaves')
            water = index('water')
        else:
            leaf = _hashes_for_name('minecraft:dark_oak_leaves', protocol=protocol)[0]
            water = _hashes_for_name('minecraft:water', protocol=protocol)[0]
        return bot, actor, blocks, leaf, water

    def test_dark_oak_dry_support_and_auxiliary_layer_controls(self):
        cube = ((0,0,0,1,1,1),)
        for protocol in (2169, 2225, 2259):
            with self.subTest(protocol=protocol):
                bot, actor, blocks, leaf, water = self.fixture(protocol)
                for runtime in range(leaf,leaf+4) if protocol == 2225 else (leaf,):
                    put_block(blocks, (0,65,0,0), runtime)
                    self.assertEqual(bot.observed_block_name((0,65,0)), 'minecraft:dark_oak_leaves')
                    self.assertEqual(bot.observed_block_collision_boxes((0,65,0)), cube)
                    self.assertIs(bot.observed_dry_stance((0,66,0)), True)
                    self.assertEqual(bot.stationary_supported_feet(), (.5,66.,.5))
                put_block(blocks, (0,65,0,1), water)
                self.assertIsNone(bot.observed_block_collision_boxes((0,65,0)))
                self.assertIs(bot.observed_dry_stance((0,66,0)), False)
                self.assertIsNone(bot.stationary_supported_feet())
                forget_block(blocks, (0,65,0,1))
                self.assertIsNone(bot.observed_block_collision_boxes((0,65,0)))
                self.assertIsNone(bot.observed_dry_stance((0,66,0)))
                self.assertIsNone(bot.stationary_supported_feet())

    def test_off_center_footprint_rechecks_neighboring_leaf_layer(self):
        bot, actor, blocks, leaf, water = self.fixture(2225)
        for x in (0,1):
            put_block(blocks, (x,65,0,0), leaf)
        actor._positions.observe((.95,67.62,.5),'Respawn')
        actor._positions.set_origin(actor.position)
        self.assertEqual(bot.stationary_supported_feet(), (.95,66.,.5))
        put_block(blocks, (1,65,0,1), water)
        self.assertIs(bot.observed_dry_stance((0,66,0)), True)
        self.assertIsNone(bot.stationary_supported_feet())
        forget_block(blocks, (1,65,0,1))
        self.assertIsNone(bot.stationary_supported_feet())
