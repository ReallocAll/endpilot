"""Contracts for versioned Endstone item metadata and its registry gate."""

import unittest

from endpilot.item_registry import _family_items, _matches_vanilla_item_names, _matches_vanilla_item_registry, vanilla_item_stack_limits
from endpilot.recipes import _vanilla_recipe_tags


class ItemRegistryFamiliesTest(unittest.TestCase):
    def test_item_metadata_follows_the_exact_server_registry(self):
        names = {row[0]: name for name, row in _family_items(819).items()}
        self.assertTrue(_matches_vanilla_item_registry(819, names))
        self.assertFalse(_matches_vanilla_item_registry(2259, names))
        self.assertFalse(_matches_vanilla_item_registry(818, names))
        names[321] = "example:replacement"
        self.assertFalse(_matches_vanilla_item_registry(819, names))

    def test_tag_names_survive_renumbering_without_authorizing_static_ids(self):
        names = {row[0]: name for name, row in _family_items(819).items()}
        names[265], names[267] = names[267], names[265]
        self.assertTrue(_matches_vanilla_item_names(819, names))
        self.assertFalse(_matches_vanilla_item_registry(819, names))
        names[265] = names[267]
        self.assertFalse(_matches_vanilla_item_names(819, names))

    def test_removed_items_and_changed_tag_members_do_not_inherit_the_base(self):
        old_limits = vanilla_item_stack_limits(819)
        self.assertEqual(old_limits["minecraft:iron_pickaxe"], 1)
        self.assertNotIn("minecraft:sulfur", old_limits)
        self.assertIn("minecraft:sulfur", vanilla_item_stack_limits(2259))
        self.assertNotIn("minecraft:poplar_planks", _vanilla_recipe_tags(819)["minecraft:planks"])
        self.assertIn("minecraft:poplar_planks", _vanilla_recipe_tags(2259)["minecraft:planks"])

    def test_818_uses_only_the_exact_older_identifier_set(self):
        disc = "minecraft:music_disc_lava_chicken"
        ids = {row[0]: name for name, row in _family_items(819).items()}
        self.assertFalse(_matches_vanilla_item_names(818, ids))
        ids.pop(_family_items(819)[disc][0])
        self.assertTrue(_matches_vanilla_item_names(818, ids))
        self.assertFalse(_matches_vanilla_item_registry(818, ids))
        self.assertNotIn(disc, vanilla_item_stack_limits(818))
        self.assertNotIn(disc, _vanilla_recipe_tags(818)["minecraft:music_disc"])
        self.assertIn(disc, _vanilla_recipe_tags(819)["minecraft:music_disc"])
        ids[0] = "custom:unexpected"
        self.assertFalse(_matches_vanilla_item_names(818, ids))

    def test_859_accepts_shared_names_without_importing_numeric_ids(self):
        ids = {row[0]: name for name, row in _family_items(860).items()}
        self.assertTrue(_matches_vanilla_item_names(859, ids))
        self.assertFalse(_matches_vanilla_item_registry(859, ids))
        self.assertEqual(_vanilla_recipe_tags(859), _vanilla_recipe_tags(844))
        ids.pop(next(iter(ids)))
        self.assertFalse(_matches_vanilla_item_names(859, ids))

    def test_shared_hotfix_registry_keeps_both_network_numbers_usable(self):
        names = {row[0]: name for name, row in _family_items(2169).items()}
        self.assertTrue(_matches_vanilla_item_registry(2168, names))
        self.assertEqual(vanilla_item_stack_limits(2168), vanilla_item_stack_limits(2169))
        self.assertEqual(_vanilla_recipe_tags(2168), _vanilla_recipe_tags(2169))
