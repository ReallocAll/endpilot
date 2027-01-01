"""Construct the standalone and movement-embedded variants of item use."""

from bedrock_protocol import v282, v332, v340, v407, v428, v431, v712, v944, v1001

from ._item_stack_codec import _wire_item_stack


def item_use_packet(b, action, *, position, face, slot, item, origin, click, target, packed=False):
    """Use the native transaction schema, including its own enums and item layout."""
    version = b.VERSION
    if version < 431:
        if packed and version < 428:
            raise NotImplementedError("this protocol lacks movement-embedded item use")
        if item.id:
            raise NotImplementedError("legacy ItemInstance use requires an empty hand")
        family = v428 if packed else v407
        if version < 407:
            family = v282 if version < 332 else v332 if version < 340 else v340
        transaction = family.ItemUseInventoryTransaction()
    elif version < 712:
        family = v431
        transaction = family.ItemUseInventoryTransaction() if packed else family.CerealizedItemUseInventoryTransaction()
    elif version >= 2168:
        transaction = b.ItemUseInventoryTransaction()
    elif packed:
        family = v944 if version >= 944 else v712
        transaction = family.ItemUseInventoryTransaction()
    else:
        family = v1001 if version >= 1001 else v944 if version >= 944 else v712
        transaction = family.CerealizedItemUseInventoryTransaction()

    transaction.action_type = type(transaction.action_type)[action]
    if version >= 712:
        transaction.trigger_type = type(transaction.trigger_type).PLAYER_INPUT
    transaction.pos = type(transaction.pos)(x=position[0], y=position[1], z=position[2])
    transaction.face = face
    transaction.slot = slot
    if version >= 2193:
        transaction.hand = b.HandSlot.MAINHAND
    if version >= 431:
        transaction.item = _wire_item_stack(item, type(transaction.item))
    transaction.from_pos = b.Vec3(x=origin[0], y=origin[1], z=origin[2])
    transaction.click_pos = b.Vec3(x=click[0], y=click[1], z=click[2])
    if version >= 340:
        transaction.target_block_id = target
    if version >= 712:
        transaction.client_predicted_result = type(transaction.client_predicted_result).SUCCESS
    if version >= 944:
        transaction.client_cooldown_state = type(transaction.client_cooldown_state).OFF

    if packed:
        if version < 2168:
            return family.PackedItemUseLegacyInventoryTransaction(transaction=transaction)
        return b.PackedItemUseLegacyInventoryTransaction(transaction=transaction)
    if version < 1001:
        return b.InventoryTransactionPacket(transaction=transaction)
    return b.InventoryTransactionPacket(variant_transaction=transaction)
