"""Encode inventory requests using the selected packet schema."""

from bedrock_protocol import v282, v431, v554, v557, v712, v729


def _legacy_slot(slot):
    return v729.ItemStackRequestSlotInfo(
        full_container_name=slot.full_container_name, slot=slot.slot,
        net_id_variant=slot.net_id_variant,
    )


def _legacy_action(action, craft_results, item_names):
    name = type(action).__name__
    if name in ("TakeActionData", "PlaceActionData", "SwapActionData"):
        constructor = getattr(v729, "ItemStackRequestAction" + name.removesuffix("ActionData"))
        kwargs = {"src": _legacy_slot(action.source), "dst": _legacy_slot(action.destination)}
        if name != "SwapActionData":
            kwargs["amount"] = action.amount
        return constructor(**kwargs)
    if name in ("DropActionData", "DestroyActionData", "ConsumeActionData"):
        constructor = getattr(v729, "ItemStackRequestAction" + name.removesuffix("ActionData"))
        kwargs = {"src": _legacy_slot(action.source), "amount": action.amount}
        if name == "DropActionData":
            kwargs["randomly"] = action.randomly
        return constructor(**kwargs)
    if name == "CreateActionData":
        return v282.ItemStackRequestActionCreate(results_index=action.results_index)
    if name == "CraftRecipeActionData":
        return v712.ItemStackRequestActionCraftRecipe(
            recipe_net_id=action.recipe_net_id, num_crafts=action.num_crafts,
        )
    if name == "CraftRecipeAutoActionData":
        if item_names is None:
            raise ValueError("legacy automatic crafting requires the item registry")
        ingredients = []
        for ingredient in action.ingredients:
            descriptor = ingredient.item_descriptor
            matches = [item_id for item_id, item_name in item_names.items()
                       if item_name == descriptor.full_name]
            if len(matches) != 1:
                raise ValueError(f"legacy crafting ingredient has ambiguous item ID: {descriptor.full_name}")
            ingredients.append(v554.SerializedRecipeIngredient(
                descriptor=v554.ItemDescriptor(internal_type=v554.ItemDescriptor.InternalType.DEFAULT,
                    id=matches[0], aux_value=descriptor.aux_value), stack_size=ingredient.stack_size))
        return v557.ItemStackRequestActionCraftRecipeAuto(
            recipe_net_id=action.recipe_net_id, num_crafts=action.num_crafts,
            num_ingredients=len(ingredients), ingredients=ingredients)
    if name == "CraftResultsActionData" and craft_results is not None:
        if len(action.craft_results) != len(craft_results):
            raise ValueError("legacy craft result count does not match recipe")
        return v431.ItemStackRequestActionCraftResults_DEPRECATEDASKTYLAING(
            craft_results=[v282.SerializedNetworkItemInstanceDescriptor(
                id=result.item_id, stack_size=result.count, aux_value=result.aux_value,
                block_runtime_id=result.block_runtime_id & 0xFFFFFFFF,
                user_data_buffer=result.user_data_buffer,
            ) for result in craft_results], num_crafts=action.num_crafts,
        )
    raise ValueError(f"legacy item request action {name} is not supported")


def item_request_packet(binding, request, *, craft_results=None, item_names=None):
    """Convert only schemas whose legacy representations have been verified."""
    if binding.VERSION >= 2168:
        return binding.ItemStackRequestPacket(requests=[request])
    if binding.VERSION < 776:
        raise ValueError("legacy item requests before protocol 776 are not supported")
    legacy = v729.ItemStackRequestData(
        client_request_id=request.client_request_id,
        actions=[_legacy_action(action, craft_results, item_names) for action in request.actions],
        strings_to_filter=request.strings_to_filter,
        strings_to_filter_origin=request.strings_to_filter_origin,
    )
    return binding.ItemStackRequestPacket(requests=[legacy])
