"""Translate item stack observations at the native codec boundary."""

from copy import copy
from dataclasses import dataclass, replace

from bedrock_protocol import (
    ItemStackNetId, NetworkItemStackDescriptor, SerializedNetworkItemStackDescriptor,
    v282, v332, v340, v407, v431, v1001,
)


@dataclass(frozen=True, slots=True)
class _ObservedLegacyStack:
    id: int
    stack_size: int
    aux_value: int
    net_id_variant: int | None
    block_runtime_id: int
    user_data_buffer: bytes
    wire_net_id: object | None
    instance: object | None = None


def _stack_net_id(item) -> int | None:
    net_id = getattr(item, "net_id_variant", getattr(item, "net_id", None))
    return None if net_id is None else int(getattr(net_id, "raw_id", net_id))


def _descriptor_fields(item):
    return dict(id=item.id, stack_size=item.stack_size, aux_value=item.aux_value,
                block_runtime_id=item.block_runtime_id, user_data_buffer=item.user_data_buffer)


def _normalize_item_stack(item, *, legacy_net_id=None):
    if isinstance(item, v407.InventoryContentItem):
        return _normalize_item_stack(item.item, legacy_net_id=item.net_id)
    if isinstance(item, (v282.ItemInstance, v332.ItemInstance, v340.ItemInstance)):
        # This layout packs the count into the low byte of the aux value
        # and carries the stack network ID in its surrounding packet.
        if item.id in (0, -1):
            return _ObservedLegacyStack(item.id, 0, 0, None, 0, b"", None)
        return _ObservedLegacyStack(
            item.id, item.aux_value & 0xFF, item.aux_value >> 8,
            None if legacy_net_id is None else legacy_net_id.raw_id,
            0, b"", legacy_net_id, item,
        )
    if isinstance(item, (NetworkItemStackDescriptor, v282.SerializedNetworkItemStackDescriptor)):
        return _ObservedLegacyStack(
            **_descriptor_fields(item), net_id_variant=_stack_net_id(item),
            wire_net_id=getattr(item, "net_id_variant", getattr(item, "net_id", None)),
        )
    return item


def _normalize_inventory_slot(packet):
    return _normalize_item_stack(packet.item, legacy_net_id=getattr(packet, "net_id", None))


def _wire_item_stack(item, descriptor):
    """Encode a cached descriptor in the layout declared by the packet."""
    if type(item) is descriptor:
        return item
    if descriptor is v340.ItemInstance:
        # Retain tags, placement restrictions and shield state on split stacks.
        original = getattr(item, "instance", None)
        stack = copy(original) if original is not None else descriptor(id=item.id)
        stack.aux_value = (item.aux_value << 8) | item.stack_size
        return stack
    raw_id = _stack_net_id(item)
    net_id = None if raw_id is None else ItemStackNetId(raw_id=raw_id)
    if descriptor is NetworkItemStackDescriptor:
        return descriptor(**_descriptor_fields(item), net_id=net_id)
    if descriptor is v282.SerializedNetworkItemStackDescriptor:
        return descriptor(**_descriptor_fields(item), net_id_variant=getattr(item, "wire_net_id", net_id))
    if descriptor is SerializedNetworkItemStackDescriptor:
        return descriptor(**_descriptor_fields(item), net_id_variant=raw_id)
    raise TypeError(f"unsupported item stack descriptor {descriptor.__name__}")


def _stack_at_count(item, count: int):
    if count == 0:
        return SerializedNetworkItemStackDescriptor()
    if isinstance(item, _ObservedLegacyStack):
        return replace(item, stack_size=count)
    fields = _descriptor_fields(item)
    fields["stack_size"] = count
    return SerializedNetworkItemStackDescriptor(**fields, net_id_variant=_stack_net_id(item))


def _inventory_mismatch_packet(binding):
    version = binding.VERSION
    if version < 1001:
        return binding.InventoryTransactionPacket(transaction=v431.InventoryMismatchData(
            transaction=v431.InventoryTransaction(actions=[]),
        ))
    family = v1001 if version < 2168 else binding
    return binding.InventoryTransactionPacket(variant_transaction=family.InventoryMismatchData(
        transaction=family.InventoryTransaction(actions=[]),
    ))


def _drop_item_packet(binding, slot, source, amount):
    packet = binding.InventoryTransactionPacket()
    if binding.VERSION < 1001:
        normal = packet.transaction
        action_type = v340.InventoryAction if binding.VERSION < 431 else v431.InventoryAction
    else:
        normal = packet.variant_transaction
        action_type = v1001.CerealizedInventoryAction if binding.VERSION < 2168 else binding.InventoryAction
    world = action_type()
    inventory = action_type()
    source_type = type(world.source)
    world.source = source_type(type=binding.InventorySourceType.WORLD_INTERACTION,
                               flags=source_type.InventorySourceFlags.NO_FLAG)
    inventory.source = source_type(type=binding.InventorySourceType.CONTAINER_INVENTORY,
                                   container_id=binding.ContainerID.INVENTORY)
    inventory.slot = slot
    world.to_item_descriptor = _wire_item_stack(_stack_at_count(source, amount), type(world.to_item_descriptor))
    inventory.from_item_descriptor = _wire_item_stack(source, type(inventory.from_item_descriptor))
    remaining = _stack_at_count(source, source.stack_size - amount)
    inventory.to_item_descriptor = _wire_item_stack(remaining, type(inventory.to_item_descriptor))
    normal.transaction = type(normal.transaction)(actions=[world, inventory])
    if binding.VERSION < 1001:
        packet.transaction = normal
    else:
        packet.variant_transaction = normal
    return packet
