"""Dry exit previews agree with typed terrain observations."""

from unittest import TestCase

from endpilot import Client
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, forget_block


class DryExits(TestCase):
    stand = (0, 66, 0)
    target = (1, 66, 0)
    level_exits = frozenset({(-1, 66, 0), (1, 66, 0), (0, 66, -1), (0, 66, 1)})

    @staticmethod
    def fixture(number):
        actor, blocks = RegionNativeModel().fixture(number)
        bot = Client("DryExits", protocol=number)
        bot._live.movement, bot._live.blocks = actor, blocks
        protocol = actor.packets.protocol
        binding = protocol.binding

        def update(cell, name):
            x, y, z = cell
            runtime_id = _hashes_for_name(name, protocol=number)[0]
            blocks._on_packet(protocol.encode(binding.UpdateBlockPacket(
                pos=binding.BlockPos(x=x, y=y, z=z), runtime_id=runtime_id,
            )))

        return bot, blocks, update

    def test_placement_preview_matches_observed_geometry_without_mutation(self):
        for number in (2225, 2259):
            for name in ("minecraft:crafting_table", "minecraft:furnace"):
                for low_ceiling in (False, True):
                    with self.subTest(protocol=number, name=name, low_ceiling=low_ceiling):
                        bot, blocks, update = self.fixture(number)
                        if low_ceiling:
                            update((1, 68, 0), "minecraft:stone")
                        revision = blocks._navigation_revision
                        before = bot.observed_dry_exits(self.stand)
                        self.assertEqual(set(before), self.level_exits)

                        preview = bot.observed_dry_exits(self.stand, placement=(self.target, name))
                        expected = self.level_exits - {self.target}
                        if not low_ceiling:
                            expected |= {(1, 67, 0)}
                        self.assertIsInstance(preview, tuple)
                        self.assertCountEqual(preview, expected)
                        self.assertEqual(blocks._navigation_revision, revision)
                        self.assertTrue(bot.observed_block(self.target).is_air)
                        self.assertTrue(bot.observed_block(self.target, layer=1).is_air)
                        self.assertEqual(bot.observed_dry_exits(self.stand), before)

                        update(self.target, name)
                        self.assertEqual(bot.observed_dry_exits(self.stand), preview)

    def test_uncertain_or_unsupported_projection_returns_none(self):
        for number in (2225, 2259):
            with self.subTest(protocol=number):
                bot, blocks, update = self.fixture(number)
                self.assertIsNone(bot.observed_dry_exits(self.stand, placement=(self.target, "minecraft:sand")))
                update(self.target, "minecraft:stone")
                self.assertIsNone(bot.observed_dry_exits(
                    self.stand, placement=(self.target, "minecraft:crafting_table"),
                ))
                update(self.target, "minecraft:air")
                forget_block(blocks, (*self.target, 1))
                self.assertIsNone(bot.observed_dry_exits(
                    self.stand, placement=(self.target, "minecraft:crafting_table"),
                ))
                self.assertTrue(bot.observed_block(self.target, layer=0).is_air)
                self.assertIsNone(bot.observed_block(self.target, layer=1))

                update((0, 65, 0), "minecraft:air")
                self.assertIsNone(bot.observed_dry_exits(self.stand))
                forget_block(blocks, (0, 65, 0, 0))
                self.assertIsNone(bot.observed_dry_exits(self.stand))
