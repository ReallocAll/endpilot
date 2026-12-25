"""Offline identity/compatibility contracts; not new-version movement measurements."""
import asyncio
import hashlib
from importlib.resources import files
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from endpilot import block_data as bd
from endpilot.biome_data import vanilla_biomes
from endpilot.block_catalog import vanilla_blocks, vanilla_block_drops
from endpilot.blocks import Blocks, _prepare_block_palette, vanilla_block_state_from_properties
from endpilot.item_registry import vanilla_item_stack_limits
from bedrock_protocol import nbt


class Registry2259(unittest.TestCase):
    def test_pinned_complete_artifacts_and_license(self):
        root=files("endpilot").joinpath("data","v2259")
        manifest=json.loads(root.joinpath("manifest.json").read_bytes())
        self.assertEqual(manifest["source"],"EndstoneMC/bedrock-data@6a4ae4634be8e2b4e9f3889f6b7cc9dc30175855")
        self.assertEqual(manifest["source_tree"],"f022538ce441cd6339bf2eee7d06a98f9426ec9f")
        self.assertEqual(manifest["upstream"]["game"]["protocol"],2259)
        self.assertEqual(manifest["upstream"]["palette"],{"type":"hashed","block_state_version":18168865})
        self.assertIn("CC BY 4.0",manifest["license_text"])
        for name,digest in manifest["sha256"].items():
            self.assertEqual(hashlib.sha256(root.joinpath(name).read_bytes()).hexdigest(),digest,name)
        self.assertEqual(manifest["counts"]["states"],25047)
        self.assertEqual(manifest["counts"]["exact_identity"],23908)

    def test_all_exact_typed_hash_identities_roundtrip(self):
        names,hashed=bd._registry_2259()
        self.assertEqual((len(names),len(hashed)),(1507,25047))
        for network,(name,properties,row) in hashed.items():
            if name=="minecraft:unknown":
                self.assertIsNone(bd._lookup_state_ids(name,properties,protocol=2259))
                continue
            self.assertEqual(bd._lookup_state_ids(name,properties,protocol=2259),(None,network))
            self.assertEqual(bd._vanilla_state_properties(name,network,hashed=True,protocol=2259),properties)
            self.assertIsNone(bd.vanilla_block_state(network,hashed=False,protocol=2259))
            if row[1]<0:
                state=bd.vanilla_block_state(network,hashed=True,protocol=2259)
                self.assertIsNone(state.collision_boxes)
                self.assertIsNone(state.outline)
                self.assertIsNone(state.mining_rule)
                self.assertFalse(state.unit_cube)
                self.assertFalse(bd._vanilla_state_survival_break_observed(network,hashed=True,protocol=2259))

    def test_static_comparable_stone_but_unmeasured_special_not_invented(self):
        stone=bd.vanilla_block_state(2150698529,hashed=True,protocol=2259)
        self.assertEqual(stone.name,"minecraft:stone")
        self.assertTrue(stone.unit_cube)
        self.assertEqual(stone.collision_boxes,((0,0,0,1,1,1),))
        self.assertTrue(bd._vanilla_state_survival_break_observed(2150698529,hashed=True,protocol=2259))
        self.assertEqual(vanilla_block_drops("minecraft:stone",{},tool="minecraft:wooden_pickaxe",protocol=2259),("minecraft:cobblestone",))
        old=bd.vanilla_block_state(2150698529,hashed=True)
        self.assertEqual(stone.collision_boxes,old.collision_boxes)
        chest=bd.vanilla_block_state(741882976,hashed=True,protocol=2259)
        self.assertEqual(chest.name,"minecraft:chest")
        self.assertIsNone(chest.collision_boxes)
        self.assertFalse(chest.unit_cube)
        self.assertIsNone(chest.dry_collision_boxes)
        self.assertFalse(chest.dry_owner_contained)

    def test_hashed_only_public_and_nbt_lookup(self):
        s=vanilla_block_state_from_properties("minecraft:stone",{},hashed=True,protocol=2259)
        self.assertEqual((s.runtime_id,s.light_emission,s.light_filter),(2150698529,0,15))
        self.assertIsNone(vanilla_block_state_from_properties("minecraft:stone",{},hashed=False,protocol=2259))
        tag=nbt.CompoundTag({"name":nbt.StringTag("minecraft:stone"),
                             "states":nbt.CompoundTag({}),"version":nbt.IntTag(18168865)})
        self.assertEqual(bd.lookup_vanilla_block_state(tag,protocol=2259),(None,2150698529))
        self.assertEqual(bd.lookup_vanilla_block_state(tag,protocol=2225),(3317,2150698529))
        self.assertIsNone(bd._lookup_state_ids("minecraft:oak_stairs",{"upside_down_bit":True},protocol=2259))

    def test_versioned_public_catalogs(self):
        self.assertEqual(len(vanilla_blocks(2259)),1507)
        self.assertEqual(vanilla_blocks(2259)["minecraft:stone"].hardness,1.5)
        self.assertEqual(len(vanilla_biomes(2259)),90)
        self.assertEqual(vanilla_biomes(2259)[1].name,"minecraft:plains")
        limits=vanilla_item_stack_limits(2259)
        self.assertEqual(len(limits),2109)
        self.assertEqual(limits["minecraft:wooden_pickaxe"],1)
        self.assertEqual(limits["minecraft:stone"],64)
        self.assertEqual(vanilla_item_stack_limits(2225)["minecraft:stone"],64)
        root=files("endpilot").joinpath("data")
        old=json.loads(root.joinpath("v2225","recipe-tags.json").read_bytes())
        new=json.loads(root.joinpath("v2259","recipe-tags.json").read_bytes())
        self.assertEqual(len(new),79)
        for name,items in old.items():
            self.assertEqual(set(new[name]),set(items),name)

    def test_live_gate_requires_verified_2259_and_hashed_registry(self):
        b=object.__new__(Blocks)
        b._protocol=2259
        b.packets=NS(protocol=NS(number=2259))
        b._custom_blocks=False
        b.hashed_runtime_ids=True
        b._verified_vanilla_palette_protocol=None
        self.assertIsNone(b.block_state_by_id(2150698529))
        b._verified_vanilla_palette_protocol=2259
        self.assertEqual(b.block_state_by_id(2150698529).name,"minecraft:stone")
        b.hashed_runtime_ids=False
        self.assertIsNone(b.block_state_by_id(3317))
        b.hashed_runtime_ids=True
        b._custom_blocks=True
        self.assertIsNone(b.block_state_by_id(2150698529))
        self.assertFalse(bd.matches_vanilla_palette(0x449B4D8291A8C9A2,[],protocol=2259))
        self.assertFalse(bd.matches_vanilla_palette(637271386114107523,[],protocol=2259))
        # The digest path uses the versioned declaration codec and ordering.
        with patch.object(bd,"_VANILLA_BLOCK_PROPERTIES_SHA256_2259",hashlib.sha256(b"ab").hexdigest()), \
             patch.object(bd._core,"encode",side_effect=lambda protocol,item,**kwargs:item.name.encode()) as encode:
            self.assertTrue(bd.matches_vanilla_palette(637271386114107523,[NS(name="b"),NS(name="a")],protocol=2259))
            self.assertEqual([call.args[0] for call in encode.call_args_list],[2259,2259])
        asyncio.run(_prepare_block_palette(2259))


class RecipeRegistryIdentity(unittest.TestCase):
    def test_requires_exact_observed_item_registry_for_2259_recipe_tags(self):
        from endpilot.item_registry import _items_2259, _matches_2259_item_registry
        names = {row[0]: name for name, row in _items_2259().items()}
        self.assertTrue(_matches_2259_item_registry(names))
        self.assertFalse(_matches_2259_item_registry({}))
        item = next(iter(names))
        self.assertFalse(_matches_2259_item_registry({**names, item: "test:changed"}))
        names.pop(item)
        self.assertFalse(_matches_2259_item_registry(names))
