import unittest
from types import SimpleNamespace

from endpilot._item_request_wire import item_request_packet
from endpilot.protocol import Protocol


class ItemRequestWire(unittest.TestCase):
    def test_transfer_and_crafting_actions_round_trip(self):
        for number in (924, 944, 975, 1001, 2168, 2259):
            with self.subTest(number=number):
                protocol = Protocol(number)
                b = protocol.binding
                cereal = b.ItemStackRequestCereal
                source = cereal.SlotInfoData(full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName.CRAFTING_INPUT_CONTAINER), slot=28, net_id_variant=7)
                dest = cereal.SlotInfoData(full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER), slot=2, net_id_variant=0)
                actions = [cereal.CraftRecipeActionData(recipe_net_id=4, num_crafts=1),
                           cereal.ConsumeActionData(amount=1, source=source),
                           cereal.PlaceActionData(amount=1, source=source, destination=dest)]
                request = b.ItemStackRequestPacketData.RequestData(
                    client_request_id=b.ItemStackRequestId(raw_id=-3), actions=actions,
                    strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN)
                packet = protocol.decode(protocol.encode(item_request_packet(b, request)))
                actual, = packet.requests
                self.assertEqual(actual.client_request_id.raw_id, -3)
                self.assertEqual(len(actual.actions), 3)
                place = actual.actions[-1]
                self.assertEqual((place.src.slot, place.dst.slot) if number < 2168
                                 else (place.source.slot, place.destination.slot), (28, 2))

    def test_legacy_craft_results_preserve_recipe_item_ids(self):
        result = SimpleNamespace(item_id=25, count=4, aux_value=2,
                                 block_runtime_id=11, user_data_buffer=b"")
        for number in (776, 786, 800, 819, 827, 844, 860, 898, 924, 944, 975, 1001):
            with self.subTest(number=number):
                protocol = Protocol(number)
                b = protocol.binding
                cereal = b.ItemStackRequestCereal
                data = cereal.NetworkItemInstanceDescriptorData(
                    item_descriptor=cereal.ItemNameDescriptorData(full_name="minecraft:stone", aux_value=2),
                    stack_size=4, block_runtime_id=11, user_data_buffer=b"")
                request = b.ItemStackRequestPacketData.RequestData(
                    actions=[cereal.CraftResultsActionData(craft_results=[data], num_crafts=2)])
                packet = protocol.decode(protocol.encode(item_request_packet(b, request, craft_results=[result])))
                action = packet.requests[0].actions[0]
                self.assertEqual((action.craft_results[0].id, action.craft_results[0].stack_size,
                                  action.craft_results[0].aux_value, action.num_crafts), (25, 4, 2, 2))

    def test_legacy_auto_craft_uses_registry_and_selected_variant(self):
        for number in (776, 786, 800, 819, 827, 844, 860, 898, 924, 944, 975, 1001):
            with self.subTest(number=number):
                protocol = Protocol(number)
                b = protocol.binding
                cereal = b.ItemStackRequestCereal
                ingredient = cereal.RecipeIngredientData(
                    item_descriptor=cereal.ItemNameDescriptorData(full_name="minecraft:oak_log", aux_value=0),
                    stack_size=1)
                request = b.ItemStackRequestPacketData.RequestData(actions=[
                    cereal.CraftRecipeAutoActionData(recipe_net_id=22, num_crafts=2, ingredients=[ingredient])])
                raw = item_request_packet(b, request, item_names={17: "minecraft:oak_log"})
                action = protocol.decode(protocol.encode(raw)).requests[0].actions[0]
                self.assertEqual((action.recipe_net_id, action.num_crafts, action.num_ingredients), (22, 2, 1))
                self.assertEqual((action.ingredients[0].descriptor.id, action.ingredients[0].stack_size), (17, 1))
                with self.assertRaisesRegex(ValueError, "ambiguous"):
                    item_request_packet(b, request, item_names={17: "minecraft:oak_log", 18: "minecraft:oak_log"})

    def test_unmapped_legacy_actions_fail_before_encoding(self):
        b = Protocol(1001).binding
        cereal = b.ItemStackRequestCereal
        request = b.ItemStackRequestPacketData.RequestData(
            actions=[cereal.CraftResultsActionData(craft_results=[], num_crafts=1)])
        with self.assertRaisesRegex(ValueError, 'CraftResultsActionData'):
            item_request_packet(b, request)


if __name__ == '__main__':
    unittest.main()
