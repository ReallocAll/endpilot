import unittest
from importlib import import_module

from bedrock_protocol import v282, v554, v567, v685
from endpilot.protocol import Protocol
from endpilot.recipes import Recipes
from test_ordinary_protocol_actions import Wire


class LegacyRecipeCatalog(unittest.TestCase):
    def test_legacy_catalog_packet_preserves_recipe_and_ingredients(self):
        for version in (776, 786, 800, 818, 819, 827, 844, 859, 860, 898, 924, 944, 975, 1001):
            with self.subTest(version=version):
                protocol = Protocol(version)
                b = protocol.binding
                module = import_module(b.CraftingDataPacket.__module__)
                ingredient = v554.SerializedRecipeIngredient(
                    descriptor=v554.ItemDescriptor(internal_type=v554.ItemDescriptor.InternalType.DEFAULT,
                                                   id=17, aux_value=0), stack_size=1)
                payload = v685.ShapelessRecipePayload(recipe_id="test:planks", net_id=12, tag="crafting_table",
                    ingredients=[ingredient], results=[v282.SerializedNetworkItemInstanceDescriptor(id=5, stack_size=4)])
                entry = module.CraftingDataEntry(entry_type=v282.CraftingDataEntryType.SHAPELESS_RECIPE,
                                                  shapeless_recipe=payload)
                packet = b.CraftingDataPacket(crafting_entries=[entry], clear_recipes=True)
                recipes = Recipes(Wire(version), {17: "minecraft:oak_log", 5: "minecraft:oak_planks"},
                                  _observe_catalog=False)
                recipes.load(protocol.decode(protocol.encode(packet)))
                result = recipes.get("test:planks")
                self.assertEqual((result.net_id, result.ingredients[0].name, result.results[0].name),
                                 (12, "minecraft:oak_log", "minecraft:oak_planks"))
                recipes.close()

    def test_smithing_before_templates_preserves_tag_wildcard(self):
        protocol = Protocol(568)
        descriptor = v554.ItemDescriptor
        base = v554.SerializedRecipeIngredient(
            descriptor=descriptor(internal_type=descriptor.InternalType.ITEM_TAG, name="test:tools"),
            stack_size=1,
        )
        addition = v554.SerializedRecipeIngredient(
            descriptor=descriptor(internal_type=descriptor.InternalType.DEFAULT, id=2, aux_value=0),
            stack_size=1,
        )
        payload = v567.SmithingTransformRecipePayload(
            recipe_id="test:upgrade", net_id=3, base_ingredient=base, addition_ingredient=addition,
            result=v282.SerializedNetworkItemInstanceDescriptor(id=4, stack_size=1), tag="smithing_table",
        )
        entry = v567.CraftingDataEntry(entry_type=v282.CraftingDataEntryType.SMITHING_TRANSFORM_RECIPE,
                                       smithing_transform_recipe=payload)
        packet = protocol.binding.CraftingDataPacket(crafting_entries=[entry], clear_recipes=True)
        recipes = Recipes(Wire(568), {2: "test:ingot", 4: "test:result"}, _observe_catalog=False)
        self.addCleanup(recipes.close)
        recipes.load(protocol.decode(protocol.encode(packet)))
        tool, ingot = recipes.get("test:upgrade").ingredients
        self.assertEqual((tool.tag, tool.aux_value), ("test:tools", 32767))
        self.assertEqual((ingot.name, ingot.aux_value), ("test:ingot", 0))


if __name__ == '__main__':
    unittest.main()
