"""Server-issued creative catalog and the local player's creative transactions."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from bedrock_protocol import GameType

from .data.v2225.armor_values import ARMOR_VALUES
from .data.v2225.stack_limits import STACK_LIMITS
from .compression import PacketConnection
from .inventory import (
    _ARMOR_SLOT_NAMES, _DAMAGE_OFFHAND_SLOT, _CraftingGridEndpoint, _armor_slot_index, _correct_observed_item,
    _exchange_receipt, _normal_armor_fits_slot, _response_item, _stack_snapshot, _valid_transfer_stack,
)
from .item_user_data import read_item_user_data
from .recipes import _PERSONAL_GRID_SLOTS


_INVENTORY = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
_PLAYER_CONTAINERS = (_INVENTORY, "HOTBAR_CONTAINER", "INVENTORY_CONTAINER")
_ARMOR = "ARMOR_CONTAINER"
_OFFHAND, _OFFHAND_REQUEST_SLOT = _DAMAGE_OFFHAND_SLOT[0], 1
# Plain protocol 2225 descriptors from the creative catalog. Shields include eight extra zero bytes.
_OFFHAND_CATALOG_USER_DATA = {"minecraft:shield": bytes(18), "minecraft:arrow": bytes(10)}
_IRON_ARMOR_ITEMS = ("minecraft:iron_helmet", "minecraft:iron_chestplate", "minecraft:iron_leggings", "minecraft:iron_boots")
_CARVED_PUMPKIN = "minecraft:carved_pumpkin"
_CREATIVE_HEADWEAR = frozenset({
    _CARVED_PUMPKIN, "minecraft:piglin_head", "minecraft:skeleton_skull", "minecraft:creeper_head",
    "minecraft:wither_skeleton_skull", "minecraft:zombie_head", "minecraft:dragon_head", "minecraft:player_head",
})


@dataclass(frozen=True, slots=True)
class CreativeItemDescriptor:
    item_id: int
    name: str | None
    count: int
    aux_value: int
    block_runtime_id: int
    user_data_buffer: bytes

    @property
    def nbt(self) -> dict:
        """Decode a fresh copy of the NBT carried in the server's item data."""
        return read_item_user_data(self.user_data_buffer)


@dataclass(frozen=True, slots=True)
class CreativeEntry:
    net_id: int
    group_index: int | None
    item: CreativeItemDescriptor


@dataclass(frozen=True, slots=True)
class CreativeGroup:
    category: str
    name: str
    icon: CreativeItemDescriptor


@dataclass(frozen=True, slots=True)
class CreativeCatalog:
    groups: tuple[CreativeGroup, ...]
    entries: tuple[CreativeEntry, ...]


@dataclass(frozen=True, slots=True)
class CreativeRequestProgress:
    slot: int
    action: Literal["take", "destroy", "destroy_grid", "destroy_armor", "destroy_offhand"]
    request_id: int
    submitted: bool | None
    verdict: object | None = None


@dataclass(frozen=True, slots=True)
class CreativeClearSlot:
    slot: int
    status: Literal["pending", "unknown", "already_empty", "cleared", "rejected", "unconfirmed"]
    verdict: object | None = None


@dataclass(frozen=True, slots=True)
class CreativeClearResult:
    slots: tuple[CreativeClearSlot, ...]

    @property
    def complete(self) -> bool:
        return all(slot.status in ("already_empty", "cleared") for slot in self.slots)


@dataclass(frozen=True, slots=True)
class CreativeArmorClearSlot:
    slot: Literal["head", "chest", "legs", "feet"]
    status: Literal["pending", "unknown", "already_empty", "cleared", "rejected", "unconfirmed"]
    staging_slot: int | None = None
    unequip: CreativeRequestProgress | None = None
    destroy: CreativeRequestProgress | None = None
    staged: Literal["confirmed", "unknown"] | None = None


@dataclass(frozen=True, slots=True)
class CreativeArmorClearResult(CreativeClearResult):
    armor: tuple[CreativeArmorClearSlot, ...]

    @property
    def complete(self) -> bool:
        return super(CreativeArmorClearResult, self).complete and all(
            slot.status in ("already_empty", "cleared") for slot in self.armor
        )


@dataclass(frozen=True, slots=True)
class CreativeCraftingGridClearResult(CreativeArmorClearResult):
    crafting_grid: tuple[CreativeClearSlot, ...]

    @property
    def complete(self) -> bool:
        return super(CreativeCraftingGridClearResult, self).complete and all(
            slot.status in ("already_empty", "cleared") for slot in self.crafting_grid
        )


@dataclass(frozen=True, slots=True)
class CreativeOffhandClearResult(CreativeCraftingGridClearResult):
    offhand: CreativeClearSlot

    @property
    def complete(self) -> bool:
        return (super(CreativeOffhandClearResult, self).complete
                and self.offhand.status in ("already_empty", "cleared"))


@dataclass(frozen=True, slots=True)
class CreativeOperationProgress:
    """Confirmed verdicts and submission state when a composite action raises."""

    requests: tuple[CreativeRequestProgress, ...]
    clear_result: CreativeClearResult | None = None


class _Progress:
    def __init__(self):
        self.requests: list[CreativeRequestProgress] = []
        self.interrupted = False

    def start(self, slot, action, request_id):
        step = len(self.requests)
        self.requests.append(CreativeRequestProgress(slot, action, request_id, False))

        def update(submitted, verdict=None):
            previous = self.requests[step]
            self.requests[step] = replace(
                previous, submitted=submitted, verdict=previous.verdict if verdict is None else verdict,
            )

        return update

    def attach(self, error, clear_result=None):
        self.interrupted = True
        error.creative_progress = CreativeOperationProgress(tuple(self.requests), clear_result)


def creative_packet_ids(binding):
    return (
        binding.CreativeContentPacket.ID, binding.SetPlayerGameTypePacket.ID,
        binding.UpdatePlayerGameTypePacket.ID, binding.SetDefaultGameTypePacket.ID,
    )


def _stack_key(item_id, aux_value, block_runtime_id, user_data_buffer):
    return int(item_id), int(aux_value), int(block_runtime_id) & 0xFFFFFFFF, bytes(user_data_buffer)


def _player_slot_corrections(verdict, slot):
    return [
        entry
        for container in verdict.containers or ()
        if (container.full_container_name.name.name in _PLAYER_CONTAINERS
            and container.full_container_name.dynamic_id is None)
        for entry in container.slots
        if int(entry.slot) == slot
    ]


def _effective_game_mode(mode: GameType | None, default: GameType | None) -> GameType | None:
    if mode is not None and mode.name == "DEFAULT":
        mode = default
    if mode is not None and mode.name in ("DEFAULT", "UNDEFINED"):
        return None
    return mode


class CreativeInventory:
    def __init__(self, packets, inventory, containers, unique_id, item_names, initial_packets, *, on_game_mode=None):
        self._packets = packets
        self._inventory = inventory
        self._containers = containers
        self._unique_id = unique_id
        self._item_names = item_names
        self._default_mode = None
        self._own_mode = None
        self._on_game_mode = on_game_mode
        self._game_mode_generation = object()
        self._game_mode_observers: dict[object, Callable[[GameType | None], None]] = {}
        self._content = None
        self.catalog: CreativeCatalog | None = None
        self._entries: dict[int, CreativeEntry] = {}
        self._binding = packets.protocol.binding
        self._packet_ids = creative_packet_ids(self._binding)
        for packet in initial_packets:
            self._apply(packet)
        self._unsubscribe = packets.subscribe_raw(self._on_packet)
        subscribe_reader_end = getattr(packets, "subscribe_reader_end", None)
        self._unsubscribe_reader_end = (
            None if subscribe_reader_end is None else subscribe_reader_end(self._reset)
        )

    @property
    def game_mode(self) -> GameType | None:
        return _effective_game_mode(self._own_mode, self._default_mode)

    def subscribe_game_mode(self, callback: Callable[[GameType | None], None]) -> Callable[[], None]:
        observers = self._game_mode_observers
        token = object()
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)

        return unsubscribe

    def _item(self, descriptor):
        item_id = int(descriptor.id)
        return CreativeItemDescriptor(
            item_id, self._item_names.get(item_id),
            int(descriptor.stack_size), int(descriptor.aux_value),
            int(descriptor.block_runtime_id), bytes(descriptor.user_data_buffer),
        )

    def _load(self, packet):
        entries = []
        armor_names = ARMOR_VALUES if self._packets.protocol.number == 2225 else _IRON_ARMOR_ITEMS
        for entry in packet.entries:
            net_id = int(entry.creative_item_net_id)
            item = self._item(entry.item_descriptor)
            if item.name in armor_names:
                # Preserve the descriptor across identical announcements. A change and
                # later restoration still has a new identity when an equip reply arrives.
                previous = self._entries.get(net_id)
                if previous is not None and previous.item == item:
                    item = previous.item
            entries.append(CreativeEntry(net_id, getattr(entry, "group_index", None), item))
        self.catalog = CreativeCatalog(
            tuple(CreativeGroup(group.creative_item_category.name, group.name, self._item(group.icon))
                  for group in getattr(packet, "groups", ())),
            tuple(entries),
        )
        self._entries = {entry.net_id: entry for entry in entries}

    def _apply(self, packet):
        b = self._binding
        if isinstance(packet, b.StartGamePacket):
            self._own_mode = packet.entity_game_type
            self._default_mode = packet.settings.game_type
        elif isinstance(packet, b.SetPlayerGameTypePacket):
            self._own_mode = packet.player_game_type
        elif isinstance(packet, b.UpdatePlayerGameTypePacket):
            if int(packet.target_player) != self._unique_id:
                return
            self._own_mode = packet.player_game_type
        elif isinstance(packet, b.SetDefaultGameTypePacket):
            self._default_mode = packet.default_game_type
        elif isinstance(packet, b.CreativeContentPacket):
            self._content = packet
            self._load(packet)
            return
        if self._on_game_mode is not None:
            self._on_game_mode(self.game_mode)

    def _on_packet(self, raw):
        b = self._binding
        if raw.packet_id == b.DisconnectPacket.ID:
            self._reset()
        elif raw.packet_id == b.ItemRegistryPacket.ID and self._content is not None:
            self._load(self._content)
        elif raw.packet_id in self._packet_ids:
            previous_mode = self.game_mode
            self._apply(self._packets.protocol.decode(raw))
            mode = self.game_mode
            if mode != previous_mode:
                self._game_mode_generation = object()
                PacketConnection._notify(self._game_mode_observers.values(), mode)

    def _reset(self, _cause=None):
        self._own_mode = self._default_mode = None
        self._game_mode_generation = object()
        self._content = self.catalog = None
        self._entries.clear()
        self._game_mode_observers.clear()

    def close(self):
        self._unsubscribe()
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
        self._reset()

    def _window(self):
        if self._inventory._request_stream_ended:
            raise ConnectionError("item-stack request stream is closed")
        if self.game_mode != self._binding.GameType.CREATIVE:
            raise PermissionError("the server has not granted creative mode to this player")
        window = self._containers.window
        if window is None or window.container_type != "INVENTORY":
            raise RuntimeError("open the player inventory screen before a creative action")
        return window

    def _entry(self, entry: CreativeEntry):
        if self._entries.get(entry.net_id) is not entry:
            raise ValueError("entry must come from the current creative catalog")
        return entry.item

    @staticmethod
    def _check_slot(slot):
        if type(slot) is not int or not 0 <= slot < 36:
            raise ValueError("inventory slot must be between 0 and 35")

    @staticmethod
    def _check_amount(amount):
        if type(amount) is not int or not 1 <= amount <= 255:
            raise ValueError("amount must be between 1 and 255")

    def _observed(self, slot):
        item = self._inventory.slots.get(slot)
        if item is None:
            raise RuntimeError(f"inventory slot {slot} has not been observed")
        return item

    def _require_window(self, window):
        if self._window() is not window:
            raise RuntimeError("the creative action's inventory window changed")

    def _entry_for_action(self, net_id):
        self._window()
        entry = self._entries.get(net_id) if type(net_id) is int else None
        if entry is None:
            raise ValueError("ID must come from the current creative catalog")
        return entry

    async def take_id(self, net_id, slot, amount, *, timeout=15):
        entry = self._entry_for_action(net_id)
        return await self.take(entry, slot, amount, timeout=timeout, queued=True)

    async def take(self, entry, slot, amount, *, timeout, queued=False, progress=None):
        window = self._window()
        self._check_slot(slot)
        self._check_amount(amount)
        item = self._entry(entry)
        observed = self._observed(slot)
        b = self._binding
        cereal = b.ItemStackRequestCereal
        request_id = self._inventory._allocate_request_id()
        output = b.SerializedNetworkItemStackDescriptor(
            id=item.item_id, stack_size=amount, aux_value=item.aux_value, net_id_variant=None,
            block_runtime_id=item.block_runtime_id & 0xFFFFFFFF, user_data_buffer=item.user_data_buffer,
        )
        actions = [
            cereal.CraftCreativeActionData(creative_item_net_id=entry.net_id, num_crafts=1),
            cereal.PlaceActionData(
                amount=amount, source=self._slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
                destination=self._slot_info(_INVENTORY, slot, int(observed.net_id_variant or 0)),
            ),
        ]
        return await self._request(request_id, window, slot, observed, output, actions, entry,
                                   timeout=timeout, queued=queued, progress=progress)

    async def take_to_grid(self, entry, slot, amount, *, replace, crafting, timeout):
        window = self._window()
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        mode_generation = self._game_mode_generation

        def require_action():
            self._require_personal_action(window, deadline, "creative grid placement")
            if self._game_mode_generation is not mode_generation:
                raise RuntimeError("the creative grid placement's mode changed before submission")
            item = self._entry(entry)
            if not item.item_id or self._item_names.get(item.item_id) != item.name or item.name not in STACK_LIMITS:
                raise ValueError("the creative item needs a registered identity and a known stack limit")
            limit = STACK_LIMITS[item.name]
            if type(amount) is not int or not 1 <= amount <= limit:
                raise ValueError(f"amount must be between 1 and {limit} for this creative item")

        require_action()
        self._check_grid_slot(slot)
        if type(replace) is not bool:
            raise ValueError("replace must be a boolean")
        original = crafting._known_grid_slot(window, slot)
        replacing = replace and not self._grid_empty(original)
        if replacing:
            if not _valid_transfer_stack(original) or not original.id:
                raise ValueError("crafting grid replacement requires an observed stack with a valid network ID")
        elif not self._grid_empty(original):
            raise ValueError("the crafting grid slot must be observed empty")

        inventory = self._inventory
        endpoints = frozenset((_CraftingGridEndpoint(id(window), slot, personal=True),))
        expected = {slot: crafting._grid_state(slot)}
        b = self._binding
        cereal = b.ItemStackRequestCereal
        request_id = inventory._allocate_request_id()
        old_net_id = int(original.net_id_variant) if replacing else None
        actions = []
        if replacing:
            actions.append(cereal.DestroyActionData(
                amount=int(original.stack_size), source=self._slot_info("CRAFTING_INPUT_CONTAINER", slot, old_net_id),
            ))
        actions.extend((
            cereal.CraftCreativeActionData(creative_item_net_id=entry.net_id, num_crafts=1),
            cereal.PlaceActionData(amount=amount, source=self._slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
                                   destination=self._slot_info("CRAFTING_INPUT_CONTAINER", slot, 0)),
        ))
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id), actions=actions,
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observed_occupied = False

        def observe(_, item):
            nonlocal observed_occupied
            if _valid_transfer_stack(item) and item.id and item.net_id_variant != old_net_id:
                observed_occupied = True

        def unconfirmed():
            if not self._personal_action_is_current(window, mode_generation):
                return
            item = crafting._known_grid_slot(window, slot)
            old_stack = replacing and item is not None and item.net_id_variant == old_net_id
            if old_stack or (not observed_occupied and self._grid_empty(item)):
                # A report of the destroyed stack or the empty slot may predate the placement.
                crafting._invalidate_grid_slot(slot)

        def apply(reply):
            if replacing or reply.result.name == "SUCCESS":
                unconfirmed()

        def at_write():
            require_action()
            crafting._require_grid_state(window, expected)
            owner = inventory._pending_requests[request_id]
            if inventory._has_submitted_request(endpoints, except_request=owner):
                raise RuntimeError("the crafting grid slot has a pending item-stack request")
            if replacing and crafting._known_grid_slot(window, slot) is None:
                raise RuntimeError("the crafting grid slot is no longer observed")
            if not replacing and not crafting._has_observed_empty_grid_slot(window, slot):
                raise RuntimeError("the crafting grid slot is no longer observed empty")
            crafting._invalidate_grid_slot(slot)

        async with asyncio.timeout_at(deadline):
            return await inventory._request_item_stack(
                request, apply, timeout=None, _endpoints=endpoints, _at_write=at_write,
                _exclusive_exchange=True, _on_unconfirmed=unconfirmed, _on_slot_observed=observe,
                _on_failed_submission=unconfirmed if replacing else None,
            )

    async def destroy(self, slot, amount, *, timeout, queued=False, progress=None):
        window = self._window()
        self._check_slot(slot)
        self._check_amount(amount)
        observed = self._inventory.slots.get(slot)
        if observed is None:
            raise ValueError(f"inventory slot {slot} has not been observed")
        if not observed.id or amount > int(observed.stack_size):
            raise ValueError("the observed inventory stack has fewer items than requested")
        b = self._binding
        request_id = self._inventory._allocate_request_id()
        action = b.ItemStackRequestCereal.DestroyActionData(
            amount=amount, source=self._slot_info(_INVENTORY, slot, int(observed.net_id_variant or 0)),
        )
        return await self._request(request_id, window, slot, observed, observed, [action], None,
                                   timeout=timeout, queued=queued, progress=progress)

    @staticmethod
    def _is_standard_headwear(item: CreativeItemDescriptor) -> bool:
        # Stock headwear uses a block descriptor with no custom item data.
        return (item.name in _CREATIVE_HEADWEAR and item.count == 1 and not item.aux_value and bool(item.block_runtime_id)
                and item.user_data_buffer == bytes(10))

    def _observed_replaceable_headwear(self):
        observed = self._observed_armor_for_clear(0)
        if observed is None:
            return None
        item = self._item(observed)
        if _normal_armor_fits_slot(item.name, 0) or self._is_standard_headwear(item):
            return observed
        return None

    async def equip_armor(self, entry, slot, *, replace=False, timeout):
        window = self._window()
        if type(slot) is not int or not 0 <= slot < len(_ARMOR_SLOT_NAMES):
            raise ValueError("armor slot must be between 0 and 3")
        if type(replace) is not bool:
            raise ValueError("replace must be a boolean")
        item = self._entry(entry)
        modern = self._packets.protocol.number == 2225
        name = item.name
        empty = self._armor_empty(slot)
        headwear = modern and slot == 0 and self._is_standard_headwear(item)
        if modern:
            supported = (self._item_names.get(item.item_id) == name
                         and (_normal_armor_fits_slot(name, slot)
                              or (slot == 1 and name == "minecraft:elytra")
                              or (slot == 0 and empty and name == _CARVED_PUMPKIN)
                              or headwear))
        else:
            supported = name == _IRON_ARMOR_ITEMS[slot]
        if not supported:
            raise ValueError("creative catalog item is not supported in the selected armor slot")
        replacing = modern and replace and not empty
        inventory = self._inventory
        expected = None
        if replacing:
            original = self._observed_replaceable_headwear() if headwear else inventory.armor_slots.get(slot)
            expected = _stack_snapshot(original)
            if headwear and expected is None:
                raise ValueError("headwear replacement requires a fully observed single helmet or standard headwear stack")
            if expected is None or not expected.item_id or expected.count != 1 or (expected.net_id or 0) <= 0:
                raise ValueError("armor replacement requires an observed single stack with a valid network ID")
        elif not empty:
            raise ValueError("the armor slot must be observed empty")

        b = self._binding
        cereal = b.ItemStackRequestCereal
        armor_endpoint = (_ARMOR, slot)
        request_id = inventory._allocate_request_id()
        actions = []
        if replacing:
            actions.append(cereal.DestroyActionData(amount=1, source=self._slot_info(_ARMOR, slot, expected.net_id)))
        actions.extend((
            cereal.CraftCreativeActionData(creative_item_net_id=entry.net_id, num_crafts=1),
            cereal.PlaceActionData(amount=1, source=self._slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
                                   destination=self._slot_info(_ARMOR, slot, 0)),
        ))
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=actions,
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        changed = False
        empty_at_write = None

        def at_write():
            nonlocal empty_at_write
            self._require_window(window)
            self._entry(entry)
            if modern and self._containers._window_close_requested:
                raise RuntimeError("the creative action's inventory window is closing")
            if replacing:
                current = self._observed_replaceable_headwear() if headwear else inventory.armor_slots.get(slot)
                if _stack_snapshot(current) != expected:
                    raise RuntimeError("the creative armor slot changed before submission")
                # A submitted destroy can consume the old stack even if the verdict is unavailable.
                inventory._set_armor_slot(slot, None)
                inventory._unconfirmed_swap_slots.add(armor_endpoint)
            elif not self._armor_empty(slot):
                raise RuntimeError("the creative armor slot changed before submission")
            else:
                empty_at_write = inventory.armor_slots.get(slot)

        def uncertain():
            nonlocal changed
            changed = True

        def observe(_, observed):
            if replacing or observed is None or observed.id or observed.stack_size or observed.net_id_variant:
                uncertain()

        def apply(response):
            if response.result.name != "SUCCESS" or changed or self._containers.window is not window:
                return
            if modern and (self._containers._window_close_requested or self.game_mode != b.GameType.CREATIVE):
                return
            if not replacing and not self._armor_empty(slot):
                return
            latest = self._entries.get(entry.net_id)
            if latest is None or latest.item is not item:
                # The receipt can't identify which version of the catalog item was equipped.
                if not replacing and inventory.armor_slots.get(slot) is empty_at_write:
                    inventory._set_armor_slot(slot, None)
                return
            if modern:
                correction = _exchange_receipt(response, (_ARMOR,), slot)
            else:
                corrections = [correction for container in response.containers or ()
                               if container.full_container_name.name.name == _ARMOR
                               and container.full_container_name.dynamic_id is None
                               for correction in container.slots if int(correction.slot) == slot]
                correction = corrections[0] if len(corrections) == 1 else None
            if correction is None or int(correction.amount) != 1:
                return
            net_id = correction.item_stack_net_id
            if net_id is None or int(net_id.raw_id) <= 0 or (replacing and int(net_id.raw_id) == expected.net_id):
                return
            equipped = b.SerializedNetworkItemStackDescriptor(
                id=item.item_id, stack_size=1, aux_value=item.aux_value, net_id_variant=int(net_id.raw_id),
                block_runtime_id=item.block_runtime_id & 0xFFFFFFFF, user_data_buffer=item.user_data_buffer,
            )
            inventory._set_armor_slot(slot, equipped)
            if replacing:
                inventory._unconfirmed_swap_slots.discard(armor_endpoint)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _at_write=at_write, _on_slot_observed=observe,
            _on_unconfirmed=uncertain, _creative_armor=True, _exclusive_exchange=replacing,
        )

    def _is_plain_offhand_item(self, item: CreativeItemDescriptor) -> bool:
        plain_data = _OFFHAND_CATALOG_USER_DATA.get(item.name)
        return (plain_data is not None and item.item_id != 0 and self._item_names.get(item.item_id) == item.name
                and item.count == 1 and not item.aux_value and not item.block_runtime_id
                and item.user_data_buffer == plain_data)

    def _offhand_entry_by_name(self, name: str) -> CreativeEntry:
        if not isinstance(name, str) or name not in _OFFHAND_CATALOG_USER_DATA:
            raise ValueError("name must be minecraft:shield or minecraft:arrow")
        if self.catalog is None:
            raise RuntimeError("the creative catalog has not been observed")
        entries = self.catalog.entries
        matches = [entry for entry in entries if entry.item.name == name and self._is_plain_offhand_item(entry.item)]
        if len(matches) != 1:
            raise ValueError(f"the creative catalog must contain exactly one plain {name} entry")
        entry = matches[0]
        if sum(candidate.net_id == entry.net_id for candidate in entries) != 1:
            raise ValueError("the selected creative catalog network ID is duplicated")
        return entry

    async def equip_offhand(self, entry, amount, *, timeout):
        window = self._window()
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        self._require_offhand_action(window, deadline)
        item = self._entry(entry)
        if not self._is_plain_offhand_item(item):
            raise ValueError("creative offhand equipment requires a plain shield or ordinary arrow from the catalog")
        limit = STACK_LIMITS[item.name]
        if type(amount) is not int or not 1 <= amount <= limit:
            raise ValueError(f"amount must be between 1 and {limit} for this offhand item")

        inventory = self._inventory
        endpoints = frozenset((_DAMAGE_OFFHAND_SLOT,))
        if inventory._requests_for_endpoints(endpoints):
            raise RuntimeError("the offhand has an unsettled item-stack request")
        original = self._observed_offhand()
        if original is None or original.id or inventory._swap_slots_need_observation(endpoints):
            raise ValueError("the offhand must be observed empty")

        b = self._binding
        cereal = b.ItemStackRequestCereal
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.CraftCreativeActionData(creative_item_net_id=entry.net_id, num_crafts=1),
                     cereal.PlaceActionData(amount=amount,
                                            source=self._slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
                                            destination=self._slot_info(_OFFHAND, _OFFHAND_REQUEST_SLOT, 0))],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        # A submitted request can settle after its caller stops waiting.
        mode_generation = self._game_mode_generation
        observed_occupied = False

        def observe(_, item):
            nonlocal observed_occupied
            if _valid_transfer_stack(item) and item.id:
                observed_occupied = True

        def unconfirmed():
            if (self._game_mode_generation is not mode_generation or observed_occupied or inventory._request_stream_ended
                    or self._containers.window is not window or self._containers._window_close_requested):
                return
            # A repeated empty observation can still be from before the reported placement.
            observed = self._observed_offhand()
            if observed is not None and not observed.id:
                self._invalidate_offhand_observation()

        def apply(reply):
            if reply.result.name == "SUCCESS":
                unconfirmed()

        def at_write():
            self._require_offhand_action(window, deadline)
            if self._game_mode_generation is not mode_generation:
                raise RuntimeError("the creative offhand action's mode changed before submission")
            self._entry(entry)
            own = inventory._pending_requests[request_id]
            if any(other is not own for other in inventory._requests_for_endpoints(endpoints)):
                raise RuntimeError("the offhand has an unsettled item-stack request")
            if self._observed_offhand() is not original:
                raise RuntimeError("the creative offhand stack changed before submission")
            self._invalidate_offhand_observation()

        # The verdict reports the transaction. Only a full server observation can describe the item.
        async with asyncio.timeout_at(deadline):
            return await inventory._request_item_stack(
                request, apply, timeout=None, _endpoints=endpoints, _at_write=at_write,
                _exclusive_exchange=True, _on_unconfirmed=unconfirmed, _on_slot_observed=observe,
            )

    async def clear(self, slot, *, timeout):
        self._window()
        self._check_slot(slot)
        observed = self._observed(slot)
        if observed.id:
            return await self.destroy(slot, int(observed.stack_size), timeout=timeout)
        return None

    async def clear_grid_slot(self, slot, *, crafting, timeout):
        window = self._window()
        self._require_personal_action(window, None, "creative grid clear")
        self._check_grid_slot(slot)
        endpoint = _CraftingGridEndpoint(id(window), slot)
        if self._inventory._has_submitted_request((endpoint,)):
            raise RuntimeError("the crafting grid slot has a pending item-stack request")
        observed = crafting._known_grid_slot(window, slot)
        if not _valid_transfer_stack(observed):
            raise ValueError("the crafting grid slot needs an observed stack or confirmed empty slot")
        if not observed.id:
            return None
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        progress = _Progress()
        try:
            async with asyncio.timeout_at(deadline):
                return await self._destroy_grid(crafting, window, slot, observed, progress, single=True, deadline=deadline)
        except (Exception, asyncio.CancelledError) as error:
            progress.attach(error)
            raise

    async def clear_armor_slot(self, slot, *, timeout):
        window = self._window()
        self._require_personal_action(window, None, "creative armor clear")
        if type(slot) is not int and not isinstance(slot, str):
            raise ValueError("armor slot must be a name or an integer from 0 to 3")
        slot = _armor_slot_index(slot)
        if self._inventory._has_submitted_request(((_ARMOR, slot),)):
            raise RuntimeError("the armor slot has an item-stack request in flight")
        observed = self._observed_armor_for_clear(slot)
        if observed is None:
            raise ValueError("the armor slot needs an observed single stack or confirmed empty slot")
        if not observed.id:
            return None
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        progress = _Progress()
        try:
            async with asyncio.timeout_at(deadline):
                return await self._destroy_armor(window, slot, observed, progress, deadline=deadline)
        except (Exception, asyncio.CancelledError) as error:
            progress.attach(error)
            raise

    def _clear_verdict(self, slot, reply):
        if reply.result.name != "SUCCESS":
            return CreativeClearSlot(slot, "rejected", reply)
        observed = self._inventory.slots.get(slot)
        return CreativeClearSlot(slot, "cleared" if observed is not None and not observed.id
                                 else "unconfirmed", reply)

    def _clear_result(self, results):
        observed = self._inventory.slots
        return CreativeClearResult(tuple(
            replace(outcome, status="unconfirmed")
            if outcome.status in ("cleared", "already_empty")
            and (observed.get(outcome.slot) is None or observed[outcome.slot].id)
            else outcome
            for outcome in results.values()
        ))

    async def clear_inventory(self, slots, *, timeout, include_armor=False, crafting=None, include_offhand=False):
        window = self._window()
        slots = tuple(range(36) if slots is None else slots)
        for slot in slots:
            self._check_slot(slot)
        results = {slot: CreativeClearSlot(slot, "pending") for slot in slots}
        armor = [CreativeArmorClearSlot(slot, "pending") for slot in _ARMOR_SLOT_NAMES] if include_armor else []
        grid = {slot: CreativeClearSlot(slot, "pending") for slot in range(28, 32)} if crafting is not None else {}
        offhand = CreativeClearSlot(_OFFHAND_REQUEST_SLOT, "pending")
        progress = _Progress()
        main_finished = False

        def grid_has_pending_exchange(slot):
            endpoint = _CraftingGridEndpoint(id(window), slot)
            return self._inventory._has_submitted_request((endpoint,), exclusive_only=True)

        def result():
            main = self._clear_result(results)
            if not include_armor and crafting is None and not include_offhand:
                return main
            armor_result = tuple(
                replace(outcome, status="unconfirmed")
                if outcome.status in ("cleared", "already_empty") and not self._armor_empty(index)
                else outcome
                for index, outcome in enumerate(armor)
            )
            if crafting is None and not include_offhand:
                return CreativeArmorClearResult(main.slots, armor_result)
            grid_result = tuple(
                replace(outcome, status="unconfirmed")
                if outcome.status in ("cleared", "already_empty")
                and (grid_has_pending_exchange(slot) or not self._grid_empty(crafting._grid_slot(window, slot)))
                else outcome
                for slot, outcome in grid.items()
            )
            if include_offhand:
                return CreativeOffhandClearResult(main.slots, armor_result, grid_result, offhand)
            return CreativeCraftingGridClearResult(main.slots, armor_result, grid_result)

        def record_offhand(outcome):
            nonlocal offhand
            offhand = outcome

        try:
            async with asyncio.timeout(timeout) as budget:
                for slot in results:
                    self._require_window(window)
                    observed = self._inventory.slots.get(slot)
                    if observed is None:
                        results[slot] = CreativeClearSlot(slot, "unknown")
                    elif not observed.id:
                        results[slot] = CreativeClearSlot(slot, "already_empty")
                    else:
                        reply = await self.destroy(slot, int(observed.stack_size), timeout=None, progress=progress)
                        results[slot] = self._clear_verdict(slot, reply)
                main_finished = True
                for index, outcome in enumerate(armor):
                    self._require_window(window)
                    observed = self._inventory.armor_slots.get(index)
                    if observed is None:
                        armor[index] = replace(outcome, status="unknown")
                    elif self._armor_empty(index):
                        armor[index] = replace(outcome, status="already_empty")
                    else:
                        direct = self._observed_armor_for_clear(index) if (
                            self._containers._is_personal_inventory_window(window)
                            and not self._containers._window_close_requested
                            and not self._inventory._requests_for_endpoints(((_ARMOR, index),))
                            and self._inventory._main_inventory_is_known_full()
                        ) else None
                        if direct is None:
                            await self._clear_armor_slot(index, _stack_snapshot(observed), window, progress, armor)
                        else:
                            await self._destroy_armor(window, index, direct, progress, deadline=budget.when(), bulk=armor)
                        if armor[index].status != "cleared":
                            break
                for slot in grid:
                    self._require_window(window)
                    item = crafting._grid_slot(window, slot)
                    if grid_has_pending_exchange(slot):
                        grid[slot] = CreativeClearSlot(slot, "unconfirmed")
                    elif self._grid_empty(item):
                        grid[slot] = CreativeClearSlot(slot, "already_empty")
                    elif (item is None or not item.id or not 1 <= item.stack_size <= 255
                          or not item.net_id_variant or item.net_id_variant < 0):
                        grid[slot] = CreativeClearSlot(slot, "unknown")
                    else:
                        step = len(progress.requests)
                        try:
                            await self._destroy_grid(crafting, window, slot, item, progress)
                        finally:
                            verdict = progress.requests[step].verdict if len(progress.requests) > step else None
                            status = "unconfirmed"
                            if verdict is not None:
                                if verdict.result.name != "SUCCESS":
                                    status = "rejected"
                                elif self._grid_empty(crafting._grid_slot(window, slot)):
                                    status = "cleared"
                            grid[slot] = CreativeClearSlot(slot, status, verdict)
                if include_offhand:
                    deadline = budget.when()
                    self._require_offhand_action(window, deadline)
                    inventory = self._inventory
                    observed = self._observed_offhand()
                    if (inventory._swap_slots_need_observation((_DAMAGE_OFFHAND_SLOT,))
                            or inventory._requests_for_endpoints((_DAMAGE_OFFHAND_SLOT,))):
                        offhand = replace(offhand, status="unconfirmed")
                    elif observed is None:
                        offhand = replace(offhand, status="unknown")
                    elif not observed.id:
                        offhand = replace(offhand, status="already_empty")
                    else:
                        await self._destroy_offhand(window, observed, progress, record_offhand, deadline=deadline)
        except (Exception, asyncio.CancelledError) as error:
            if not main_finished:
                for request in progress.requests:
                    if request.verdict is not None and results[request.slot].status == "pending":
                        results[request.slot] = self._clear_verdict(request.slot, request.verdict)
            progress.attach(error, result())
            raise
        return result()

    def _require_offhand_action(self, window, deadline):
        self._require_personal_action(window, deadline, "creative offhand action")

    def _require_personal_action(self, window, deadline, action):
        # The send task can reach the write hook before the timeout callback runs.
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"the {action} reached its deadline before submission")
        self._require_window(window)
        if not self._containers._is_personal_inventory_window(window):
            raise RuntimeError(f"the {action} requires the player's own inventory window")
        if self._containers._window_close_requested:
            raise RuntimeError("the creative action's inventory window is closing")

    def _observed_offhand(self):
        inventory = self._inventory
        observed = inventory._damage_descriptors.get(_DAMAGE_OFFHAND_SLOT)
        if _valid_transfer_stack(observed) and _stack_snapshot(inventory.offhand_item) == _stack_snapshot(observed):
            return observed
        return None

    def _invalidate_offhand_observation(self):
        self._inventory._set_offhand_slot(None)
        self._inventory._unconfirmed_swap_slots.add(_DAMAGE_OFFHAND_SLOT)

    async def _destroy_offhand(self, window, item, progress, record, *, deadline):
        inventory = self._inventory
        b = self._binding
        slot = _OFFHAND_REQUEST_SLOT
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[b.ItemStackRequestCereal.DestroyActionData(
                amount=int(item.stack_size), source=self._slot_info(_OFFHAND, slot, int(item.net_id_variant)),
            )],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        endpoints = frozenset((_DAMAGE_OFFHAND_SLOT,))
        update_progress = progress.start(slot, "destroy_offhand", request_id)
        expected = _stack_snapshot(item)
        verdict = None
        invalidated = False
        observed_empty = False

        def invalidate():
            nonlocal invalidated
            invalidated = True

        def on_mode(mode):
            if mode != b.GameType.CREATIVE:
                invalidate()

        def observe(_, observed):
            nonlocal observed_empty
            if not _valid_transfer_stack(observed):
                invalidate()
            elif not observed.id:
                observed_empty = True
            elif observed_empty or _stack_snapshot(observed) != expected:
                invalidate()

        def at_write():
            self._require_offhand_action(window, deadline)
            if invalidated:
                raise RuntimeError("the creative offhand action's mode changed before submission")
            own = inventory._pending_requests[request_id]
            if any(other is not own for other in inventory._requests_for_endpoints(endpoints)):
                raise RuntimeError("the offhand has an unsettled item-stack request")
            if self._observed_offhand() is not item:
                raise RuntimeError("the creative offhand stack changed before submission")
            # A verdict alone cannot replace this with an observed empty stack.
            self._invalidate_offhand_observation()
            update_progress(None)

        def apply(reply):
            nonlocal verdict
            verdict = reply
            update_progress(True, reply)

        unsubscribe = self.subscribe_game_mode(on_mode)
        try:
            await inventory._request_item_stack(
                request, apply, timeout=None, _endpoints=endpoints, _at_write=at_write,
                _exclusive_exchange=True, _on_unconfirmed=invalidate, _on_slot_observed=observe,
                after_send=lambda: update_progress(True),
            )
        finally:
            unsubscribe()
            status = "unconfirmed"
            if verdict is not None:
                if verdict.result.name != "SUCCESS":
                    status = "rejected"
                elif (not invalidated and not inventory._request_stream_ended and self.game_mode == b.GameType.CREATIVE
                      and self._containers.window is window and self._containers._is_personal_inventory_window(window)
                      and not self._containers._window_close_requested):
                    receipt = _exchange_receipt(verdict, (_OFFHAND,), slot)
                    observed = self._observed_offhand()
                    if (receipt is not None and not receipt.amount and receipt.item_stack_net_id is None
                            and not inventory._swap_slots_need_observation(endpoints)
                            and observed is not None and not observed.id):
                        status = "cleared"
            record(CreativeClearSlot(slot, status, verdict))

    @staticmethod
    def _grid_empty(item):
        return item is not None and not item.id and not item.stack_size and not item.net_id_variant

    @staticmethod
    def _check_grid_slot(slot):
        if type(slot) is not int or slot not in _PERSONAL_GRID_SLOTS:
            raise ValueError("personal crafting grid slot must be between 28 and 31")

    def _personal_action_is_current(self, window, mode_generation):
        return (self._game_mode_generation is mode_generation and not self._inventory._request_stream_ended
                and self._containers.window is window and not self._containers._window_close_requested)

    async def _destroy_grid(self, crafting, window, slot, item, progress, *, single=False, deadline=None):
        inventory = self._inventory
        expected = {slot: crafting._grid_state(slot)}
        b = self._binding
        mode_generation = self._game_mode_generation
        request_id = inventory._allocate_request_id()
        action = b.ItemStackRequestCereal.DestroyActionData(
            amount=int(item.stack_size),
            source=self._slot_info("CRAFTING_INPUT_CONTAINER", slot, int(item.net_id_variant)),
        )
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id), actions=[action],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        endpoints = frozenset((_CraftingGridEndpoint(id(window), slot, personal=True, destroy=True),))
        update_progress = progress.start(slot, "destroy_grid", request_id)
        submission_uncertain = False

        def invalidate_old():
            if self._personal_action_is_current(window, mode_generation):
                current = crafting._known_grid_slot(window, slot)
                if current is not None and current.net_id_variant == item.net_id_variant:
                    crafting._invalidate_grid_slot(slot)

        def failed_submission():
            nonlocal submission_uncertain
            submission_uncertain = True
            invalidate_old()

        def at_write():
            if single:
                self._require_personal_action(window, deadline, "creative grid clear")
                if self._game_mode_generation is not mode_generation:
                    raise RuntimeError("the creative grid clear's mode changed before submission")
            else:
                self._require_window(window)
            crafting._require_grid_state(window, expected)
            if single and crafting._known_grid_slot(window, slot) is None:
                raise RuntimeError("the crafting grid slot is no longer observed")
            if any(pending.submitted for pending in inventory._requests_for_endpoints(endpoints)):
                raise RuntimeError("a crafting input has a pending item-stack request")
            update_progress(None)

        def apply(reply):
            update_progress(True, reply)
            if single:
                if not self._personal_action_is_current(window, mode_generation):
                    return
                if ((submission_uncertain or reply.result.name == "SUCCESS")
                        and not crafting._grid_state_is_current(window, slot, expected[slot])):
                    invalidate_old()
                    return
            crafting._apply_grid_destroy(window, slot, expected[slot], reply)

        return await inventory._request_item_stack(
            request, apply, timeout=None, _endpoints=endpoints, _at_write=at_write,
            after_send=lambda: update_progress(True),
            _exclusive_exchange=single, _on_unconfirmed=invalidate_old if single else None,
            _on_failed_submission=failed_submission if single else None,
        )

    def _armor_empty(self, index):
        item = self._inventory.armor_slots.get(index)
        return item is not None and not item.id and not item.stack_size and not item.net_id_variant

    def _observed_armor_for_clear(self, slot):
        inventory = self._inventory
        endpoint = (_ARMOR, slot)
        current = inventory._armor_slots.get(slot)
        received = inventory._damage_descriptors.get(endpoint)
        if (_valid_transfer_stack(current) and (not current.id or current.stack_size == 1)
                and _stack_snapshot(current) == _stack_snapshot(received)
                and not inventory._swap_slots_need_observation((endpoint,))):
            return current
        return None

    async def _destroy_armor(self, window, slot, item, progress, *, deadline, bulk=None):
        inventory = self._inventory
        b = self._binding
        mode_generation = self._game_mode_generation
        endpoint = (_ARMOR, slot)
        expected = _stack_snapshot(item)
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[b.ItemStackRequestCereal.DestroyActionData(
                amount=1, source=self._slot_info(_ARMOR, slot, expected.net_id),
            )],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        step = len(progress.requests)
        update_progress = progress.start(slot, "destroy_armor", request_id)

        def invalidate_old():
            # Armor belongs to the player across inventory windows. An old
            # receipt can disprove the same stack, but cannot replace a new one.
            if _stack_snapshot(inventory._armor_slots.get(slot)) == expected:
                inventory._set_armor_slot(slot, None)
                inventory._unconfirmed_swap_slots.add(endpoint)

        def at_write():
            self._require_personal_action(window, deadline, "creative armor clear")
            if self._game_mode_generation is not mode_generation:
                raise RuntimeError("the creative armor clear's mode changed before submission")
            if self._observed_armor_for_clear(slot) is not item:
                raise RuntimeError("the creative armor stack changed before submission")
            if bulk is not None and not inventory._main_inventory_is_known_full():
                raise RuntimeError("the main inventory is no longer confirmed full")
            invalidate_old()
            update_progress(None)

        def apply(reply):
            update_progress(True, reply)
            if reply.result.name == "SUCCESS":
                invalidate_old()

        try:
            return await inventory._request_item_stack(
                request, apply, timeout=None, _at_write=at_write, _exclusive_exchange=True, _creative_armor=True,
                _on_unconfirmed=invalidate_old, _on_failed_submission=invalidate_old,
                after_send=lambda: update_progress(True),
            )
        finally:
            if bulk is not None:
                destroy = progress.requests[step]
                reply = destroy.verdict
                status = "unconfirmed"
                if reply is not None:
                    if reply.result.name != "SUCCESS":
                        status = "rejected"
                    elif self._personal_action_is_current(window, mode_generation):
                        receipt = _exchange_receipt(reply, (_ARMOR,), slot)
                        observed = self._observed_armor_for_clear(slot)
                        if receipt is not None and not receipt.amount and observed is not None and not observed.id:
                            status = "cleared"
                bulk[slot] = replace(bulk[slot], status=status, destroy=destroy)

    @staticmethod
    def _armor_transfer_target(source, slot, verdict):
        # The correction identifies the resulting stack, which can get a new ID.
        matches = _player_slot_corrections(verdict, slot)
        if len(matches) != 1 or int(matches[0].amount) != 1:
            return None
        net_id = matches[0].item_stack_net_id
        if net_id is None or not int(net_id.raw_id):
            return None
        return replace(source, net_id=int(net_id.raw_id))

    def _staged_armor_matches(self, slot, expected):
        inventory = self._inventory
        return (expected is not None and not inventory._main_transfer_slot_is_unconfirmed(slot)
                and slot not in inventory._drop_key_counts and slot not in inventory._count_observation_gaps
                and inventory._observed_stack(slot) == expected
                and inventory._main_slot_agrees_with_equipment(slot, expected))

    async def _clear_armor_slot(self, index, source, window, progress, results):
        take_step = len(progress.requests)
        expected = None

        def track(slot, request_id, submitted, verdict=None):
            nonlocal expected
            if len(progress.requests) == take_step:
                progress.requests.append(CreativeRequestProgress(slot, "take", request_id, submitted))
            else:
                previous = progress.requests[take_step]
                progress.requests[take_step] = replace(
                    previous, submitted=submitted, verdict=previous.verdict if verdict is None else verdict,
                )
            if verdict is not None and verdict.result.name == "SUCCESS":
                expected = self._armor_transfer_target(source, slot, verdict)

        def before_destroy(request_id):
            if not self._armor_empty(index) or not self._staged_armor_matches(slot, expected):
                raise RuntimeError("the creative armor transfer changed before destruction")
            endpoints = ((None, slot), ("ARMOR_CONTAINER", index))
            pending = self._inventory._pending_requests[request_id]
            if any(other is not pending for other in self._inventory._requests_for_endpoints(endpoints)):
                raise RuntimeError("a creative armor transfer slot has an item-stack request in flight")

        try:
            await self._inventory._unequip_armor(
                index, timeout=None, before_write=lambda: self._require_window(window), track=track,
            )
            slot = progress.requests[take_step].slot
            if self._armor_empty(index) and self._staged_armor_matches(slot, expected):
                self._require_window(window)
                observed = self._inventory.slots[slot]
                b = self._binding
                action = b.ItemStackRequestCereal.DestroyActionData(
                    amount=1, source=self._slot_info(_INVENTORY, slot, expected.net_id),
                )
                await self._request(
                    self._inventory._allocate_request_id(), window, slot, observed, observed, [action], None,
                    timeout=None, queued=False, progress=progress, at_write=before_destroy,
                )
        finally:
            steps = progress.requests[take_step:]
            if steps:
                unequip = steps[0]
                destroy = steps[1] if len(steps) > 1 else None
                results[index] = self._armor_outcome(results[index], index, expected, unequip, destroy)

    def _armor_outcome(self, outcome, index, expected, unequip, destroy):
        slot = unequip.slot
        status, staged = "unconfirmed", None
        if unequip.verdict is not None and unequip.verdict.result.name != "SUCCESS":
            status = "rejected"
        elif destroy is not None and destroy.verdict is not None and destroy.verdict.result.name == "SUCCESS":
            observed = self._inventory._observed_stack(slot)
            empty = (observed is not None and not observed.item_id and not observed.count and not observed.net_id
                     and self._staged_armor_matches(slot, observed))
            if not empty:
                staged = "unknown"
            elif self._armor_empty(index):
                status = "cleared"
        elif unequip.submitted is not False:
            if destroy is not None and destroy.verdict is not None:
                status = "rejected"
            if ((destroy is None or destroy.submitted is False or destroy.verdict is not None)
                    and self._staged_armor_matches(slot, expected)):
                staged = "confirmed"
            else:
                staged = "unknown"
        return replace(outcome, status=status, staging_slot=slot, unequip=unequip, destroy=destroy, staged=staged)

    async def fill(self, slot, entry, count, *, timeout):
        window = self._window()
        self._check_slot(slot)
        self._check_amount(count)
        item = self._entry(entry)
        current = self._observed(slot)
        same = _stack_key(current.id, current.aux_value, current.block_runtime_id, current.user_data_buffer) == (
            _stack_key(item.item_id, item.aux_value, item.block_runtime_id, item.user_data_buffer)
        )
        progress = _Progress()
        try:
            async with asyncio.timeout(timeout):
                if same:
                    difference = count - int(current.stack_size)
                    if difference > 0:
                        return (await self.take(entry, slot, difference, timeout=None, progress=progress),)
                    if difference < 0:
                        return (await self.destroy(slot, -difference, timeout=None, progress=progress),)
                    return ()
                replies = ()
                if current.id:
                    reply = await self.destroy(slot, int(current.stack_size), timeout=None, progress=progress)
                    replies = (reply,)
                    if reply.result.name != "SUCCESS":
                        return replies
                    self._require_window(window)
                    if self._observed(slot).id:
                        raise RuntimeError(f"inventory slot {slot} was not confirmed empty after destruction")
                return (*replies, await self.take(entry, slot, count, timeout=None, progress=progress))
        except (Exception, asyncio.CancelledError) as error:
            progress.attach(error)
            raise

    def _slot_info(self, container, slot, net_id):
        b = self._binding
        return b.ItemStackRequestCereal.SlotInfoData(
            full_container_name=b.FullContainerName(name=b.ContainerEnumName[container], dynamic_id=None),
            slot=slot, net_id_variant=net_id,
        )

    async def _request(self, request_id, window, index, original, output, actions, entry, *,
                       timeout, queued, progress, at_write=None):
        b = self._binding
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id), actions=actions,
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        track = None if progress is None else progress.start(index, "destroy" if entry is None else "take", request_id)
        original_snapshot = _stack_snapshot(original) if at_write is not None else None
        changed = False

        def update_progress(submitted, verdict=None):
            if track is not None:
                track(submitted, verdict)

        def before_send():
            if progress is not None and progress.interrupted:
                raise RuntimeError("creative action ended before submission")
            self._require_window(window)
            if entry is not None:
                self._entry(entry)
            if at_write is not None:
                at_write(request_id)
            elif self._inventory.slots.get(index) is not original:
                raise RuntimeError("the creative action's slot changed before submission")
            update_progress(None)

        def observe(_, item):
            nonlocal changed
            if not changed and _stack_snapshot(item) != original_snapshot:
                changed = True

        def apply(response):
            update_progress(True, response)
            if at_write is not None:
                if changed:
                    # An observation can return to the original stack before the reply.
                    return
                corrections = _player_slot_corrections(response, index)
                current = self._inventory.slots.get(index)
                if len(corrections) == 1 and _stack_snapshot(current) == original_snapshot:
                    updated = _correct_observed_item(b, current, corrections[0])
                    if self._inventory._main_slot_agrees_with_equipment(
                        index, original_snapshot, correction=_stack_snapshot(updated),
                    ):
                        self._inventory._set_slot(index, updated)
                return
            for container in response.containers or ():
                if container.full_container_name.name.name not in _PLAYER_CONTAINERS:
                    continue
                for slot in container.slots:
                    if int(slot.slot) != index:
                        continue
                    current = self._inventory.slots.get(index)
                    if current is original:
                        item = output if response.result.name == "SUCCESS" else original
                        if int(slot.amount) > 0 and (item is None or not item.id):
                            self._inventory._set_slot(index, None)
                        else:
                            self._inventory._set_slot(index, _response_item(b, item, item, slot))
                    elif (current is None or not current.id or int(slot.amount) > 0):
                        corrected = _correct_observed_item(b, current, slot)
                        if corrected is not None:
                            self._inventory._set_slot(index, corrected)

        return await self._inventory._request_item_stack(
            request, apply, timeout=timeout, queued=queued,
            before_send=before_send if at_write is None else None,
            _at_write=before_send if at_write is not None else None,
            _on_slot_observed=observe if at_write is not None else None,
            after_send=lambda: update_progress(True),
        )
