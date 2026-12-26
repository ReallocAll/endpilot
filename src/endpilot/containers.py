"""Container interaction and authoritative window-open observation."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from math import isfinite
from typing import cast
from weakref import ref

from bedrock_protocol import nbt

from .data.v2225.stack_limits import STACK_LIMITS
from .anvil import AnvilPreview, _anvil_catalogue, _custom_name, _estimate_anvil
from .blocks import (
    _BlockUseOutOfRange,
    FACE_OFFSETS, HASHED_UNKNOWN_RUNTIME_ID, BlockObservation, Blocks, BlockStateObservation, ColumnCoverageInvalidated,
)
from .compression import PacketConnection
from .entities import Entities, EntityState, _LLAMA, _LlamaInventory, _player_flag_words
from .inventory import (
    HeldItemStack, _BlockTransferEndpoint, _InventoryMoveNotSubmitted, _MAIN_INVENTORY_SIZE, _PLAYER_CONTAINERS,
    _TransferEndpoint,
    _confirmed_move_amount, _correct_observed_item, _exchange_receipt, _response_item, _stack_snapshot,
    _valid_transfer_stack,
)
from .item_user_data import read_item_user_data
from .passages import _PassageClickUnavailable, _PassageObservation, _direct_passage_target
from .protocol import _supports_feature
from .recipes import _WORKBENCH_GRID_SLOTS


@dataclass(frozen=True, slots=True)
class ContainerWindow:
    container_id: int
    container_type: str
    position: tuple[int, int, int] | None
    entity_unique_id: int
    session_id: int | None = None  # Only virtual containers have a separate opening ID.
    title: str | None = None


@dataclass(frozen=True, slots=True)
class ContainerSlotChange:
    """One slot change applied to the currently observed window."""

    window: ContainerWindow
    slot: int
    before: HeldItemStack | None
    after: HeldItemStack | None


@dataclass(frozen=True, slots=True, eq=False)
class _ContainerSlotObserver:
    slot: int | None
    callback: Callable[[ContainerSlotChange], None]


@dataclass(frozen=True, slots=True)
class FurnaceProgress:
    """Tick counts reported for the active furnace-family window."""

    window: ContainerWindow
    cook_ticks: int | None = None
    burn_remaining_ticks: int | None = None
    burn_total_ticks: int | None = None


@dataclass(frozen=True, slots=True)
class BrewingProgress:
    """Reported brew ticks and fuel units for the open brewing stand."""

    window: ContainerWindow
    brew_ticks: int | None = None
    fuel_amount: int | None = None
    fuel_total: int | None = None


@dataclass(frozen=True, slots=True)
class _InventoryOpen:
    caller_owned: bool
    completion: asyncio.Future[ContainerWindow | None]


class _WindowChangedBeforeClose(RuntimeError):
    pass


class _VirtualCloseAlreadyRequested(RuntimeError):
    pass


_CHEST_BOAT = "minecraft:chest_boat"
_HOPPER_MINECART = "minecraft:hopper_minecart"
_HORSE = "minecraft:horse"
_PACK_ANIMALS = ("minecraft:donkey", "minecraft:mule")
_EQUIPMENT_ANIMALS = (_HORSE, *_PACK_ANIMALS, _LLAMA)
_HORSE_SLOT_COUNT = 2
_PACK_ANIMAL_SLOT_COUNT = 16
_PACK_ANIMAL_EQUIPMENT_SIZES = (1, _PACK_ANIMAL_SLOT_COUNT)
_HORSE_EQUIP_CONTAINER = "HORSE_EQUIP_CONTAINER"
_LLAMA_CARPETS = frozenset({
    "minecraft:white_carpet", "minecraft:orange_carpet", "minecraft:magenta_carpet", "minecraft:light_blue_carpet",
    "minecraft:yellow_carpet", "minecraft:lime_carpet", "minecraft:pink_carpet", "minecraft:gray_carpet",
    "minecraft:light_gray_carpet", "minecraft:cyan_carpet", "minecraft:purple_carpet", "minecraft:blue_carpet",
    "minecraft:brown_carpet", "minecraft:green_carpet", "minecraft:red_carpet", "minecraft:black_carpet",
})
# Canonical item registry names from the stock protocol 2225 horse slot declarations.
_HORSE_SLOT_ITEMS = {
    0: frozenset({"minecraft:saddle"}),
    1: frozenset({
        "minecraft:copper_horse_armor",
        "minecraft:diamond_horse_armor",
        "minecraft:golden_horse_armor",
        "minecraft:iron_horse_armor",
        "minecraft:leather_horse_armor",
        "minecraft:netherite_horse_armor",
    }),
}
_ENTITY_CONTAINER_LAYOUTS = {
    "minecraft:chest_minecart": ("CONTAINER", 27),
    _HOPPER_MINECART: ("HOPPER", 5),
    _CHEST_BOAT: ("CONTAINER", 27),
}


@dataclass(frozen=True, slots=True)
class _EntityContainer:
    entities: Entities
    runtime_id: int
    entity_id: int
    actor_type: str
    instance: object

    def slot_count(self, window: ContainerWindow | None) -> int | None:
        layout = _ENTITY_CONTAINER_LAYOUTS.get(self.actor_type)
        if (layout is not None and window is not None and layout[0] == window.container_type
                and self.entity_id == window.entity_unique_id):
            return layout[1]
        return None

    def is_visible(self) -> bool:
        return self.entities._actor_instance(self.runtime_id) is self.instance

    def require_visible(self) -> None:
        if not self.is_visible():
            name = self.actor_type.removeprefix("minecraft:").replace("_", " ")
            raise RuntimeError(f"the {name} is no longer observed")


def _observed_entity_container(entities: Entities, actor: EntityState | None) -> _EntityContainer | None:
    if actor is None or actor.entity_id in (0, -1):
        return None
    instance = entities._actor_instance(actor.runtime_id)
    if instance is None:
        return None
    return _EntityContainer(entities, actor.runtime_id, actor.entity_id, actor.actor_type, instance)


def _compound_field(tag, key):
    return tag[key] if isinstance(tag, nbt.CompoundTag) and key in tag else None


def _single_equipment_declaration(data, index):
    slots = _compound_field(data, "slots")
    if not isinstance(slots, nbt.ListTag) or len(slots) != 1:
        return None
    slot = slots[0]
    number = _compound_field(slot, "slotNumber")
    accepted = _compound_field(slot, "acceptedItems")
    if (not isinstance(number, nbt.IntTag) or number.value != index
            or not isinstance(accepted, nbt.ListTag) or len(accepted) != 1):
        return None
    return _compound_field(slot, "item"), _compound_field(accepted[0], "slotItem")


def _declares_pack_animal_saddle(data) -> bool:
    items = _single_equipment_declaration(data, 0)
    return items is not None and all(
        isinstance(name, nbt.StringTag) and name.value in _HORSE_SLOT_ITEMS[0]
        for name in (_compound_field(item, "Name") for item in items)
    )


def _declares_llama_carpet(data) -> bool:
    # The carpet declaration label is 1. The sole equipment slot uses index 0
    # in both complete window contents and native stack requests.
    items = _single_equipment_declaration(data, 1)
    if items is None or not all(
        isinstance(name, nbt.StringTag) and name.value == "minecraft:carpet"
        for name in (_compound_field(item, "Name") for item in items)
    ):
        return False
    display, accepted = (_compound_field(item, "Aux") for item in items)
    return (isinstance(display, nbt.ShortTag) and display.value == 32767
            and (accepted is None or (isinstance(accepted, nbt.ShortTag) and accepted.value == 32767)))


_FURNACE_SLOTS = {
    "FURNACE": ("FURNACE_INGREDIENT_CONTAINER", "FURNACE_FUEL_CONTAINER", "FURNACE_RESULT_CONTAINER"),
    "SMOKER": ("SMOKER_INGREDIENT_CONTAINER", "FURNACE_FUEL_CONTAINER", "FURNACE_RESULT_CONTAINER"),
    "BLAST_FURNACE": ("BLAST_FURNACE_INGREDIENT_CONTAINER", "FURNACE_FUEL_CONTAINER", "FURNACE_RESULT_CONTAINER"),
}
_CURSOR_WORKSTATION_BLOCKS = {
    "FURNACE": frozenset({"minecraft:furnace", "minecraft:lit_furnace"}),
    "SMOKER": frozenset({"minecraft:smoker", "minecraft:lit_smoker"}),
    "BLAST_FURNACE": frozenset({"minecraft:blast_furnace", "minecraft:lit_blast_furnace"}),
    "BREWING_STAND": frozenset({"minecraft:brewing_stand"}),
}
_FURNACE_FIELDS = {0: "cook_ticks", 1: "burn_remaining_ticks", 2: "burn_total_ticks"}
_BREWING_INPUT = "BREWING_STAND_INPUT_CONTAINER"
_BREWING_RESULT = "BREWING_STAND_RESULT_CONTAINER"
_BREWING_FUEL = "BREWING_STAND_FUEL_CONTAINER"
_BREWING_SLOTS = (
    _BREWING_INPUT,
    _BREWING_RESULT, _BREWING_RESULT, _BREWING_RESULT,
    _BREWING_FUEL,
)
_BREWING_FIELDS = {0: "brew_ticks", 1: "fuel_amount", 2: "fuel_total"}
_WINDOW_SLOT_NAMES = {**_FURNACE_SLOTS, "BREWING_STAND": _BREWING_SLOTS}
_SMITHING_SLOTS = (
    ("SMITHING_TABLE_INPUT_CONTAINER", 51),
    ("SMITHING_TABLE_MATERIAL_CONTAINER", 52),
    ("SMITHING_TABLE_TEMPLATE_CONTAINER", 53),
)
_SMITHING_RECEIPT_SLOTS = {address: index for index, address in enumerate(_SMITHING_SLOTS)}
_ANVIL_SLOTS = {1: "ANVIL_INPUT_CONTAINER", 2: "ANVIL_MATERIAL_CONTAINER"}
_ANVIL_WINDOW_SLOTS = {0: 1, 1: 2}
_ANVIL_UI_SLOTS = {1: 1, 2: 2}
_TRAPPED_CHEST = "minecraft:trapped_chest"
_IRON_PICKAXE = "minecraft:iron_pickaxe"
_PLAIN_TOOL_SWAP_NAMES = frozenset((_IRON_PICKAXE, "minecraft:diamond_shovel"))
_PAIRED_CHEST_BLOCKS = frozenset({"minecraft:chest", _TRAPPED_CHEST})
_SHULKER_BOXES = frozenset(
    f"minecraft:{color}_shulker_box" for color in (
        "black", "blue", "brown", "cyan", "gray", "green", "light_blue", "light_gray",
        "lime", "magenta", "orange", "pink", "purple", "red", "undyed", "white", "yellow",
    )
)


_ENDER_CHEST = "minecraft:ender_chest"
_BARREL = "minecraft:barrel"
_SHULKER_CONTAINER = "SHULKER_BOX_CONTAINER"
_FIXED_STORAGE_BLOCKS = _SHULKER_BOXES | {_BARREL, _ENDER_CHEST}


@dataclass(slots=True)
class _StorageBlockObservation:
    replaced: bool = False
    layout_changed: bool = False


def _storage_window_domain(block_name: str | None) -> str | None:
    if block_name in _PAIRED_CHEST_BLOCKS or block_name == _ENDER_CHEST:
        return "LEVEL_ENTITY_CONTAINER"
    if block_name == _BARREL:
        return "BARREL_CONTAINER"
    if block_name in _SHULKER_BOXES:
        return _SHULKER_CONTAINER
    return None


def _same_stack(before, current):
    if before is current:
        return True
    if before is None or current is None:
        return False
    return (before.id, before.aux_value, before.net_id_variant,
            before.block_runtime_id, before.user_data_buffer) == (
        current.id, current.aux_value, current.net_id_variant,
        current.block_runtime_id, current.user_data_buffer,
    )


def _same_slot(before, current):
    return before is current or (_same_stack(before, current) and before.stack_size == current.stack_size)


def _confirmed_entity_move(source, destination, receipts, amount, observed_slots):
    source_receipt, destination_receipt = receipts
    moved = _confirmed_move_amount(source, destination, source_receipt, destination_receipt, amount)
    if moved is None:
        return None
    if not destination.id and source_receipt.amount:
        destination_id = int(destination_receipt.item_stack_net_id.raw_id)
        if any(
            item is not None and item.id and item.net_id_variant == destination_id
            for slots, endpoints in observed_slots for index, item in slots.items() if index not in endpoints
        ):
            return None

    for receipt, item in ((source_receipt, source), (destination_receipt, destination if destination.id else source)):
        if not receipt.amount:
            continue
        if receipt.durability_correction:
            return None
        name = receipt.custom_name.unredacted_string
        if name:
            try:
                if _custom_name(read_item_user_data(item.user_data_buffer)) != name:
                    return None
            except ValueError:
                return None
    return moved


def _validate_anvil_name(new_name: str | None) -> None:
    if new_name is not None and (not isinstance(new_name, str) or not new_name):
        raise ValueError("new_name must be a nonempty string or None")


def _plain_tool_damage(item: HeldItemStack, max_damage: int) -> int | None:
    # Versioned NBT with a single TAG_Int Damage and empty can-place/can-destroy lists.
    prefix = b"\xff\xff\x01\x0a\x00\x00\x03\x06\x00Damage"
    data = item.user_data_buffer
    if (item.count != 1 or item.aux_value != 0 or item.block_runtime_id != 0
            or not data.startswith(prefix) or data[len(prefix) + 4:] != bytes(9)):
        return None
    damage = read_item_user_data(data)["Damage"]
    return damage if 0 <= damage <= max_damage else None


class Containers:
    def __init__(self, packets, movement, inventory, *, entities: Entities | None = None,
                 blocks: Blocks | None = None, item_names: Mapping[int, str] | None = None):
        self.packets = packets
        self.movement = movement
        self.inventory = inventory
        self._entities = entities
        self._blocks = blocks
        self._item_names = {} if item_names is None else item_names
        self.window: ContainerWindow | None = None
        self._window_close_requested = False
        self._dimension = None if blocks is None else blocks.dimension_id
        self._ender_session = object()
        self._layout_token = object()
        self._workbench_input_anchor: Callable[[], None] | None = None
        self._window_block_name: str | None = None
        self._window_open_block_name: str | None = None
        self._storage_block_observation: _StorageBlockObservation | None = None
        self._window_chest_halves: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None
        self._window_chest_pair_changed = False
        self._window_slot_count: int | None = None
        self._transfer_block_watches: set[Callable[[], None]] = set()
        self._slots: dict[int, object] | None = None
        self._slot_observers: list[_ContainerSlotObserver] = []
        self._unconfirmed_transfer_slots: set[int] = set()
        self._unconfirmed_block_slots: set[_BlockTransferEndpoint] = set()
        self._anvil_origins: dict[int, object] = {}
        self._slots_updated = asyncio.Event()
        self._progress: FurnaceProgress | BrewingProgress | None = None
        self._progress_waiters: set[asyncio.Future[FurnaceProgress | BrewingProgress]] = set()
        self._furnace_progress_observers: dict[object, Callable[[FurnaceProgress], None]] = {}
        self._inventory_open: _InventoryOpen | None = None
        self._block_open_requests = 0
        self._owned_block_opening = False
        self._entity_opening = False
        self._entity_container: _EntityContainer | None = None
        self._pack_animal_saddle = False
        self._pack_animal_chested_before_contents: bool | None = None
        self._llama_equipment_layout: _LlamaInventory | None = None
        self._unsubscribe = packets.subscribe_raw(self._on_packet)
        subscribe_reader_end = getattr(packets, "subscribe_reader_end", None)
        self._unsubscribe_reader_end = (
            None if subscribe_reader_end is None else subscribe_reader_end(self._on_reader_end)
        )

    def _decode_open(self, raw) -> ContainerWindow:
        packet = self.packets.protocol.decode(raw)
        return ContainerWindow(
            int(packet.container_id),
            packet.type.name if hasattr(packet.type, "name") else str(int(packet.type)),
            (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z)),
            int(packet.entity_unique_id),
        )

    def _matches_close(self, window: ContainerWindow, packet) -> bool:
        if window.session_id is not None or int(packet.container_id) != window.container_id:
            return False
        if window.container_type != "HORSE":
            return True
        types = self.packets.protocol.binding.ContainerType
        # BDS can reply with NONE even when the request names the horse window type.
        return packet.container_type in (types.HORSE, types.NONE)

    def _is_personal_inventory_window(self, window: ContainerWindow | None) -> bool:
        return (window is not None and window.container_type == "INVENTORY" and window.position is not None
                and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")
                and (window.entity_unique_id == -1 or (
                    self._entities is not None and window.entity_unique_id == self._entities._own_entity_id
                )))

    def _is_workbench_window(self, window: ContainerWindow | None) -> bool:
        return (window is not None and window.container_type == "WORKBENCH" and window.position is not None
                and window.entity_unique_id == -1
                and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"))

    def _set_window(self, window: ContainerWindow | None) -> None:
        for stop in tuple(self._transfer_block_watches):
            stop()
        self.window = window
        self._workbench_input_anchor = None
        self._window_close_requested = False
        if self.inventory is not None:
            cursor_window = self._is_workbench_window(window) or self._is_personal_inventory_window(window)
            self.inventory._set_cursor_window(window if cursor_window else None)
        self._slot_observers.clear()
        self._furnace_progress_observers.clear()
        self._layout_token = object()
        self._window_block_name = None
        self._window_open_block_name = None
        self._storage_block_observation = None
        self._window_chest_halves = None
        self._window_chest_pair_changed = False
        self._window_slot_count = None
        self._entity_container = None
        self._pack_animal_saddle = False
        self._pack_animal_chested_before_contents = None
        self._llama_equipment_layout = None
        self._slots = None
        self._unconfirmed_transfer_slots.clear()
        self._anvil_origins.clear()
        self._slots_updated.set()
        self._fail_progress_waiters(RuntimeError, "{kind} window closed or changed before a progress update")
        if window is not None and window.container_type in _FURNACE_SLOTS:
            self._progress = FurnaceProgress(window)
        elif window is not None and window.container_type == "BREWING_STAND":
            self._progress = BrewingProgress(window)
        else:
            self._progress = None

    def _observed_window_block_name(self, window: ContainerWindow) -> str | None:
        if (self.window is not window or window.container_type != "CONTAINER"
                or window.entity_unique_id != -1 or window.position is None or self._blocks is None):
            return None
        if self._window_block_name is None:
            # The first known primary layer describes this server-opened window.
            self._window_block_name = self._current_window_block_name(window)
        return self._window_block_name

    def _current_window_block_name(self, window: ContainerWindow) -> str | None:
        if self._blocks is None or window.position is None:
            return None
        return self._block_name(self._blocks.observed_block(window.position))

    @property
    def _storage_block_replaced(self) -> bool | None:
        observation = self._storage_block_observation
        # Existing window guards treat either invalidation as expired.
        return None if observation is None else observation.replaced or observation.layout_changed

    def _ordinary_chest_replaced(self) -> bool:
        return self._window_open_block_name == "minecraft:chest" and self._storage_block_replaced is True

    def _block_name(self, block: BlockObservation | None) -> str | None:
        state = None if block is None else self._blocks._vanilla_state(block.runtime_id)
        return None if state is None else state.name

    def _watch_transfer_block(
        self, position: tuple[int, int, int], observe: Callable[[str | None], None],
    ) -> Callable[[], None]:
        def observe_block(block):
            observe("minecraft:air" if block is not None and block.is_air is True else self._block_name(block))

        return self._watch_block_observation(position, observe_block)

    def _watch_block_observation(
        self, position: tuple[int, int, int], observe: Callable[[BlockObservation | None], None],
        *, window_bound: bool = True,
    ) -> Callable[[], None]:
        blocks = self._blocks
        dimension = blocks.dimension_id
        b = self.packets.protocol.binding
        snapshots = (b.SubChunkPacket.ID, b.LevelChunkPacket.ID)

        stop_updates = blocks.subscribe_block_changes(
            lambda change: observe(change.after),
            position=position, layer=0, dimension_id=dimension,
        )

        def observe_snapshot(raw):
            if raw.packet_id in snapshots and blocks.dimension_id == dimension:
                # The terrain reader applies full sections before this observer.
                observe(blocks.observed_block(position))

        stop_snapshots = self.packets.subscribe_raw(observe_snapshot)

        def stop():
            if window_bound:
                if stop not in self._transfer_block_watches:
                    return
                self._transfer_block_watches.remove(stop)
            stop_updates()
            stop_snapshots()

        if window_bound:
            self._transfer_block_watches.add(stop)
        return stop

    def _watch_fixed_storage_block(self, position, name, storage, *, window_bound=True):
        opening_id = self._blocks.observed_block(position).runtime_id

        def observe_storage(block):
            if block is None:
                return
            # A barrel can change its open state while retaining its inventory.
            changed = self._block_name(block) != _BARREL if name == _BARREL else block.runtime_id != opening_id
            if block.is_air is True or (block.runtime_id is not None and changed):
                storage.replaced = True

        return self._watch_block_observation(position, observe_storage, window_bound=window_bound)

    def _observed_window_block_state(self, window: ContainerWindow) -> BlockStateObservation | None:
        """Read the active window's primary block state for utility storage writes."""
        if (self.window is window and window.entity_unique_id == -1
                and window.position is not None and self._blocks is not None):
            return (self._blocks.observed_block_state(window.position, layer=0)
                    if _supports_feature(self.packets.protocol.number, "ordinary_survival_actions") else None)
        return None

    def _container_slot_name(self, window: ContainerWindow, slot: int) -> str:
        if window.container_type == "SMITHING_TABLE":
            if type(slot) is not int or not 0 <= slot < len(_SMITHING_SLOTS):
                raise ValueError("smithing slots are 0=base, 1=material and 2=template")
            return _SMITHING_SLOTS[slot][0]
        if window.container_type == "ANVIL":
            if slot not in _ANVIL_SLOTS:
                raise ValueError("anvil slots are 1=input and 2=material")
            return _ANVIL_SLOTS[slot]
        slots = _WINDOW_SLOT_NAMES.get(window.container_type)
        if slots is not None:
            if not 0 <= slot < len(slots):
                if window.container_type == "BREWING_STAND":
                    raise ValueError("brewing stand slots are 0=input, 1–3=bottles, 4=fuel")
                raise ValueError("furnace slots are 0=ingredient, 1=fuel, 2=result")
            return slots[slot]
        if self._observed_window_block_name(window) == "minecraft:barrel":
            return "BARREL_CONTAINER"
        return "LEVEL_ENTITY_CONTAINER"

    def _smithing_window_is_current(self, window, layout) -> bool:
        return (window is not None and self.window is window and window.container_type == "SMITHING_TABLE"
                and window.position is not None and window.entity_unique_id == -1
                and self.packets.protocol.number == 2225 and self._layout_token is layout
                and not self._window_close_requested and self._window_slot_count == len(_SMITHING_SLOTS))

    def _observed_window_slot_count(self, window: ContainerWindow) -> int | None:
        return self._window_slot_count if self.window is window else None

    def _equipment_layout_is_known(self, size: int) -> bool:
        return (self._window_slot_count == size and self._slots is not None
                and len(self._slots) == size and all(self._slots.get(index) is not None for index in range(size)))

    def _observed_cart_swap_width(self, window, cart):
        size = cart.slot_count(window)
        if size is None or not cart.is_visible() or not self._equipment_layout_is_known(size):
            return None
        if cart.actor_type == _HOPPER_MINECART:
            ids = self.packets.protocol.binding.ContainerID
            if not int(ids.FIRST) <= window.container_id <= int(ids.LAST):
                return None
        return size

    def _current_llama_equipment_layout(self, entity: _EntityContainer) -> _LlamaInventory | None:
        layout = self._llama_equipment_layout
        if layout is not None and entity.entities._observed_llama_inventory(entity.runtime_id) is layout:
            return layout
        return None

    def _animal_cargo_slot_count(self, window: ContainerWindow | None, entity: _EntityContainer) -> int | None:
        if (window is None or self.window is not window or self._entity_container is not entity or self._window_close_requested
                or window.container_type != "HORSE" or window.entity_unique_id != entity.entity_id
                or self.packets.protocol.number != 2225 or not entity.is_visible()):
            return None
        if entity.actor_type in _PACK_ANIMALS:
            return _PACK_ANIMAL_SLOT_COUNT
        if entity.actor_type == _LLAMA:
            layout = self._current_llama_equipment_layout(entity)
            if layout is not None and layout.chested:
                return layout.slot_count()
        return None

    def _equipment_player_slot_is_known(self, index: int, item, *, correction=None) -> bool:
        held = self.inventory._damage_descriptors.get((None, index))
        return (item is not None and index not in self.inventory._count_observation_gaps
                and _same_slot(item, self.inventory.item_or_empty(index))
                and (held is None or _same_slot(item, held) or _same_slot(correction, held)))

    def _ordinary_chest_width(self, window: ContainerWindow, *, observing=False) -> int | None:
        if (self.window is not window or self._window_open_block_name != "minecraft:chest"
                or self._ordinary_chest_replaced() or self._window_chest_pair_changed):
            return None
        if not observing and (self._window_close_requested or self._current_window_block_name(window) != "minecraft:chest"):
            return None
        width = self._window_slot_count
        if width == 27 and self._window_chest_halves is None:
            if self._verified_chest_halves(window.position, self._chest_facing(window.position)) is None:
                return width
        if width == 54 and self._paired_chest_window_is_current(window):
            return width
        return None

    def _cursor_workstation_is_current(self, window: ContainerWindow) -> bool:
        blocks = _CURSOR_WORKSTATION_BLOCKS.get(window.container_type)
        return (self.window is window and not self._window_close_requested and blocks is not None
                and self._window_open_block_name in blocks and self._storage_block_replaced is False
                and self._current_window_block_name(window) in blocks
                and self._equipment_layout_is_known(len(_WINDOW_SLOT_NAMES[window.container_type])))

    def _fail_progress_waiters(
        self, error_type: type[Exception], message: str, cause: BaseException | None = None,
    ) -> None:
        if not self._progress_waiters:
            return
        kind = "brewing stand" if isinstance(self._progress, BrewingProgress) else "furnace"
        for waiter in self._progress_waiters:
            if not waiter.done():
                error = error_type(message.format(kind=kind))
                error.__cause__ = cause
                waiter.set_exception(error)
                waiter.exception()
        self._progress_waiters.clear()

    def _on_reader_end(self, cause: BaseException | None) -> None:
        self._fail_progress_waiters(ConnectionError, "connection ended before a {kind} progress update", cause)
        self.close()

    def _anvil_wire_slots(self, inventory_id):
        window = self.window
        if window is not None and window.container_type == "ANVIL":
            if inventory_id == window.container_id:
                return _ANVIL_WINDOW_SLOTS
            if inventory_id == self.packets.protocol.binding.ContainerID.PLAYER_ONLY_UI:
                return _ANVIL_UI_SLOTS
        return None

    def subscribe_slot_changes(
        self, callback: Callable[[ContainerSlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Subscribe to observed slot changes until this window closes or changes."""
        if self.window is None:
            raise RuntimeError("no container is open")
        if slot is not None and (type(slot) is not int or slot < 0):
            raise ValueError("container slot must be a nonnegative integer")
        return PacketConnection._subscribe(self._slot_observers, _ContainerSlotObserver(slot, callback))

    def _record_slot_before(self, index: int, before) -> None:
        if before is not None and index not in before and any(
            observer.slot is None or observer.slot == index for observer in self._slot_observers
        ):
            before[index] = self._slots.get(index)

    def _write_window_correction(self, index, updated, before, *, additional_to=None):
        if additional_to is not None:
            endpoint = self._block_transfer_endpoint(index)
            if endpoint is not None:
                self.inventory._mark_range_overlap((endpoint,), except_request=additional_to)
        if updated is self._slots.get(index):
            return
        self._record_slot_before(index, before)
        if updated is None:
            self._slots.pop(index, None)
        else:
            self._slots[index] = updated
        self._slots_updated.set()

    def _mark_late_container_overlap(self, anchor, index, *, halves, except_request):
        # A late correction needs a physical identity from the old window.
        if anchor.window_only:
            return
        if halves is None:
            endpoint = replace(anchor, slot=index, local_slot=index)
        else:
            half_index, local_slot = divmod(index, 27)
            half = halves[half_index]
            endpoint = replace(anchor, slot=index, local_slot=local_slot, half=half, possible_halves=frozenset((half,)))
        for pending in self.inventory._requests_for_endpoints((endpoint,), allow_possible=False):
            if pending is not except_request and pending.submitted and pending.on_unconfirmed is not None:
                pending.on_unconfirmed()

    def _notify_slot_changes(self, window, before, *, complete=False) -> None:
        if before is None or self.window is not window or not self._slot_observers or (not complete and not before):
            return
        observers = tuple(self._slot_observers)
        if complete:
            selected = {observer.slot for observer in observers}
            slots = sorted(before.keys() | self._slots.keys()) if None in selected else sorted(selected)
        else:
            slots = sorted(before)
        changes = []
        for index in slots:
            previous, current = before.get(index), self._slots.get(index)
            if _same_slot(previous, current):
                continue
            changes.append(ContainerSlotChange(window, index, _stack_snapshot(previous), _stack_snapshot(current)))
        for change in changes:
            for observer in observers:
                if (observer.slot is not None and observer.slot != change.slot) or observer not in self._slot_observers:
                    continue
                try:
                    observer.callback(change)
                except (Exception, asyncio.CancelledError) as error:
                    asyncio.get_running_loop().call_exception_handler({
                        "message": "container slot observer failed", "exception": error, "callback": observer.callback,
                    })

    def _set_anvil_slot(self, index, item, before, *, corrected=False):
        previous = self._slots.get(index)
        self._record_slot_before(index, before)
        # Quantities and server-assigned net IDs can change through corrections
        # from the same stack. A new observation must still match its identity.
        if not (previous is not None and previous.id and item is not None and item.id
                and (corrected or _same_stack(previous, item))):
            self._anvil_origins[index] = object()
        if item is None:
            self._slots.pop(index, None)
        else:
            self._slots[index] = item
            if not corrected or item is not previous:
                self._unconfirmed_transfer_slots.discard(index)
        self._slots_updated.set()

    def _observe_window_slot(self, inventory_id, index, item, before):
        if self.window is None or self._slots is None:
            return
        anvil = self._anvil_wire_slots(int(inventory_id))
        if anvil is not None:
            logical = anvil.get(int(index))
            if logical is not None:
                self._set_anvil_slot(logical, item, before)
        elif int(inventory_id) == self.window.container_id:
            index = int(index)
            if self.window.session_id is not None and not 0 <= index < self._window_slot_count:
                return
            animal = self._entity_container
            if index not in self._slots and (self._llama_equipment_layout is not None
                    or animal is not None and animal.actor_type in (*_PACK_ANIMALS, _LLAMA)):
                return
            self._record_slot_before(index, before)
            self._slots[index] = item
            self._unconfirmed_transfer_slots.discard(index)
            self._observe_transfer_slot(index, item)
            self._slots_updated.set()

    def _chest_facing(self, position, *, name="minecraft:chest"):
        if self._blocks is None or not _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"):
            return None
        state = self._blocks.observed_block_state(position)
        if state is None or state.runtime_id is None or state.name != name:
            return None
        facing = state.properties.get("minecraft:cardinal_direction")
        return facing if facing in ("north", "south", "east", "west") else None

    def _chest_pair_observation(self, position):
        root = self._blocks._block_entity(position)
        if (root is None or "id" not in root or not isinstance(root["id"], nbt.StringTag)
                or root["id"].value != "Chest" or not all(
                    key in root and isinstance(root[key], nbt.IntTag) for key in ("x", "y", "z", "pairx", "pairz")
                ) or "pairlead" not in root or not isinstance(root["pairlead"], nbt.ByteTag)):
            return None
        if tuple(root[axis].value for axis in "xyz") != position or root["pairlead"].value not in (0, 1):
            return None
        return (root["pairx"].value, position[1], root["pairz"].value), int(root["pairlead"].value)

    def _verified_chest_halves(self, position, facing, *, name="minecraft:chest"):
        if facing is None or (pair := self._chest_pair_observation(position)) is None:
            return None
        other, lead = pair
        width_axis = 0 if facing in ("north", "south") else 2
        depth_axis = 2 - width_axis
        if (abs(position[width_axis] - other[width_axis]) != 1 or position[depth_axis] != other[depth_axis]
                or self._chest_facing(other, name=name) != facing
                or self._chest_pair_observation(other) != (position, 1 - lead)):
            return None
        # Either half opens the same server ordering with the lead at slots 0–26.
        return (position, other) if lead else (other, position)

    def _observed_paired_chest_halves(self, window):
        # Opening pair identity survives incomplete contents and later invalidation.
        return self._window_chest_halves if self.window is window else None

    def _paired_chest_window_is_current(self, window):
        halves = self._window_chest_halves
        name = self._window_open_block_name
        return (self.window is window and not self._window_close_requested and self._window_slot_count == 54
                and not self._window_chest_pair_changed and halves is not None and name in _PAIRED_CHEST_BLOCKS
                and self._verified_chest_halves(window.position, self._chest_facing(window.position, name=name),
                                               name=name) == halves)

    def _tracks_ender_chest(self, window):
        return self._tracks_storage_block(window, _ENDER_CHEST)

    def _ender_window_is_current(self, window):
        return self._storage_window_is_current(window, _ENDER_CHEST)

    def _tracked_shulker_name(self, window) -> str | None:
        name = self._window_open_block_name
        if name in _SHULKER_BOXES and self._tracks_storage_block(window, name):
            return name
        return None

    def _tracks_storage_block(self, window, name):
        return (self.window is window and self._window_open_block_name == name
                and self._storage_block_replaced is not None)

    def _storage_window_layout_is_bound(self, window, name):
        return (self._tracks_storage_block(window, name) and not self._storage_block_replaced
                and self._window_slot_count == 27)

    def _storage_window_is_current(self, window, name):
        return self._storage_window_layout_is_bound(window, name) and self._current_window_block_name(window) == name

    def _trapped_chest_swap_width(self, window, *, observing=False):
        if (not self._tracks_storage_block(window, _TRAPPED_CHEST) or self._storage_block_replaced
                or self._window_chest_pair_changed):
            return None
        if not observing and (self._window_close_requested or self._current_window_block_name(window) != _TRAPPED_CHEST):
            return None
        width = self._window_slot_count
        halves = self._observed_paired_chest_halves(window)
        if width == 54 and halves is not None and (observing or self._paired_chest_window_is_current(window)):
            return width
        if width != 27 or halves is not None:
            return None
        if not observing and self._verified_chest_halves(
            window.position, self._chest_facing(window.position, name=_TRAPPED_CHEST), name=_TRAPPED_CHEST,
        ) is not None:
            return None
        return width

    def _fixed_storage_write_expired(self, window):
        name = self._window_open_block_name
        return (name in _FIXED_STORAGE_BLOCKS and self._tracks_storage_block(window, name)
                and (self._window_close_requested or self._storage_block_replaced))

    def _watch_paired_chest(self, halves):
        blocks = self._blocks
        b = self.packets.protocol.binding
        lead, follower = halves
        expected = {lead: (follower, 1), follower: (lead, 0)}
        opening_ids = {position: blocks.observed_block(position).runtime_id for position in halves}

        def observe(position):
            block = blocks.observed_block(position)
            if block is not None and (block.is_air is True or (
                block.runtime_id is not None and block.runtime_id != opening_ids[position]
            )):
                self._window_chest_pair_changed = True
            if (blocks._block_entity(position) is not None
                    and self._chest_pair_observation(position) != expected[position]):
                self._window_chest_pair_changed = True

        def observe_block(change):
            position = change.after.position
            if position in expected:
                observe(position)

        def observe_world_packet(raw):
            # Blocks applies these roots before this watcher reads them.
            if raw.packet_id in (b.BlockActorDataPacket.ID, b.SubChunkPacket.ID, b.LevelChunkPacket.ID):
                for position in halves:
                    observe(position)

        stop_updates = blocks.subscribe_block_changes(observe_block, layer=0, dimension_id=blocks.dimension_id)
        stop_packets = self.packets.subscribe_raw(observe_world_packet)

        def stop():
            self._transfer_block_watches.remove(stop)
            stop_updates()
            stop_packets()

        self._transfer_block_watches.add(stop)

    def _block_transfer_endpoint(
        self, index: int, *, domain: str | None = None, observing: bool = False,
    ) -> _BlockTransferEndpoint | None:
        window = self.window
        # An entity window's position does not identify a physical block slot.
        if window is None or window.position is None or window.entity_unique_id not in (-1, 0):
            return None
        # Slot packets can still identify an already bound layout while terrain is out of view.
        storage_is_known = self._storage_window_layout_is_bound if observing else self._storage_window_is_current
        if self._tracks_ender_chest(window):
            if not 0 <= index < 27 or not storage_is_known(window, _ENDER_CHEST):
                return None
            return _BlockTransferEndpoint(
                self._dimension, self._layout_token, index, index, None, frozenset(),
                ender_session=self._ender_session, ender_known=True,
            )
        shulker_name = self._tracked_shulker_name(window)
        if shulker_name is not None and (not 0 <= index < 27 or not storage_is_known(window, shulker_name)):
            return None
        opening_pair = self._observed_paired_chest_halves(window)
        if opening_pair is not None:
            if observing and self._window_open_block_name == _TRAPPED_CHEST:
                if self._trapped_chest_swap_width(window, observing=True) != 54:
                    return None
            elif not self._paired_chest_window_is_current(window):
                return None
        position = window.position
        local_slot = index
        half = position
        possible = {position}
        block_name = self._observed_window_block_name(window)
        trapped_pair = block_name == _TRAPPED_CHEST and self._window_slot_count == 54
        if (self._window_slot_count == 54 and 0 <= index < 54 and window.container_type == "CONTAINER"
                and (block_name is None or block_name in _PAIRED_CHEST_BLOCKS)):
            half_index, local_slot = divmod(index, 27)
            name = block_name or "minecraft:chest"
            # Late pair data cannot confer physical identity on a trapped chest window.
            halves = opening_pair
            if halves is None and not trapped_pair:
                halves = self._verified_chest_halves(position, self._chest_facing(position))
            if halves is not None:
                half = halves[half_index]
                possible = {half}
            else:
                half = None
                x, y, z = position
                facing = self._chest_facing(position, name=name)
                if facing not in ("west", "east"):
                    possible.update(((x - 1, y, z), (x + 1, y, z)))
                if facing not in ("north", "south"):
                    possible.update(((x, y, z - 1), (x, y, z + 1)))
        # Only a storage block identified at open can provide cross-window
        # evidence. An unproven slot can still overlap an unsettled request.
        window_only = window.container_type == "SMITHING_TABLE" or (
                       self._blocks is not None and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")
                       and window.container_type == "CONTAINER"
                       and (_storage_window_domain(self._window_open_block_name) is None
                            or (trapped_pair and half is None)))
        possible_ender = (window_only and domain == "LEVEL_ENTITY_CONTAINER"
                          and 0 <= index < 27 and self._window_slot_count in (None, 27))
        return _BlockTransferEndpoint(
            self._dimension, self._layout_token, index, local_slot, half, frozenset(possible),
            window_only=window_only,
            ender_session=self._ender_session if possible_ender else None,
        )

    def _transfer_slot_is_unconfirmed(self, index, endpoint):
        return index in self._unconfirmed_transfer_slots or (
            endpoint is not None and (
                self.inventory is not None and self.inventory._swap_slots_need_observation((endpoint,))
                or not endpoint.window_only and any(
                    old.matches(endpoint, allow_possible=True) for old in self._unconfirmed_block_slots
                )
            )
        )

    def _mark_transfer_slot_unconfirmed(self, index, endpoint, *, window_current):
        if (endpoint is not None and not endpoint.window_only
                and (window_current or not endpoint.ender_known)):
            self._unconfirmed_block_slots.add(endpoint)
        elif window_current:
            self._unconfirmed_transfer_slots.add(index)

    def _observe_transfer_slot(self, index: int, item: object) -> None:
        if self.window is not None and self.window.session_id is not None:
            if self.inventory is not None:
                self.inventory._observe_transfer_slot((self.window, index), item)
            return
        if self._ordinary_chest_replaced():
            return
        entity = self._entity_container
        if entity is not None:
            if entity.actor_type in _PACK_ANIMALS:
                if index == 0:
                    if not self._pack_animal_saddle or self._window_slot_count not in _PACK_ANIMAL_EQUIPMENT_SIZES:
                        return
                elif self._window_slot_count != _PACK_ANIMAL_SLOT_COUNT or not 1 <= index < _PACK_ANIMAL_SLOT_COUNT:
                    return
            if entity.actor_type == _HORSE and (
                self._window_slot_count != _HORSE_SLOT_COUNT or index not in _HORSE_SLOT_ITEMS
            ):
                return
            if entity.actor_type == _LLAMA and index != 0:
                count = self._animal_cargo_slot_count(self.window, entity)
                if count is None or self._window_slot_count != count or not 1 <= index < count:
                    return
            if entity.actor_type == _CHEST_BOAT:
                count = entity.slot_count(self.window)
                if count is None or self._window_slot_count != count or not 0 <= index < count:
                    return
            if entity.actor_type == _HOPPER_MINECART and self.packets.protocol.number == 2225:
                count = self._observed_cart_swap_width(self.window, entity)
                if count is None or not 0 <= index < count:
                    return
            if self.inventory is not None and entity.is_visible():
                self.inventory._observe_transfer_slot((entity.instance, index), item)
            return
        endpoint = self._block_transfer_endpoint(index, observing=True)
        if endpoint is not None:
            if self._unconfirmed_block_slots and not endpoint.window_only:
                unresolved = set()
                for old in self._unconfirmed_block_slots:
                    if old.matches(endpoint):
                        continue
                    if (old.half is None and endpoint.half is not None and old.dimension == endpoint.dimension
                            and old.local_slot == endpoint.local_slot and endpoint.half in old.possible_halves):
                        # An exact observation covers only this one possible half.
                        possible = old.possible_halves - {endpoint.half}
                        if not possible:
                            continue
                        old = replace(old, possible_halves=possible)
                    unresolved.add(old)
                self._unconfirmed_block_slots = unresolved
            if self.inventory is not None:
                self.inventory._observe_transfer_slot(endpoint, item)

    def _on_virtual_open(self, packet) -> None:
        b = self.packets.protocol.binding
        session_id, window_id = int(packet.session_id), int(packet.container_id)
        slots = packet.slots
        causes = b.VirtualContainerCloseCause
        current = self.window
        if not session_id or (current is not None and session_id == current.session_id):
            return
        if not 1 <= len(slots) <= 54 or len(packet.title.encode("utf-8")) > 256 or window_id in {
            int(b.ContainerID.INVENTORY), int(b.ContainerID.ARMOR), int(b.ContainerID.OFFHAND),
            int(b.ContainerID.PLAYER_ONLY_UI), int(b.ContainerID.SELECTION_SLOTS),
        }:
            reject = causes.INVALID_CONTENTS
        elif self.inventory is None:
            reject = causes.CLIENT_NOT_READY
        elif current is not None:
            reject = causes.USER_BUSY
        else:
            window = ContainerWindow(window_id, "VIRTUAL_CONTAINER", None, -1, session_id, packet.title)
            self._set_window(window)
            self._window_slot_count = len(slots)
            self._slots = dict(enumerate(slots))
            self._slots_updated.set()
            return  # A successful open does not send an acknowledgement.
        asyncio.create_task(self._send_virtual_closed(session_id, reject))

    async def _send_virtual_closed(self, session_id, cause, *, before_send=None) -> None:
        b = self.packets.protocol.binding
        await self.packets.send(b.VirtualContainerClosePacket(
            session_id=session_id, kind=b.VirtualContainerCloseKind.CLOSED, cause=cause,
        ), _before_send=before_send)

    def _on_virtual_close(self, packet) -> None:
        window = self.window
        if window is None or window.session_id is None or window.session_id != int(packet.session_id):
            return
        b = self.packets.protocol.binding
        if packet.kind == b.VirtualContainerCloseKind.CONFIRMED and self._window_close_requested:
            self._set_window(None)
        elif packet.kind == b.VirtualContainerCloseKind.REQUEST and not self._window_close_requested:
            # Do not queue new inventory requests while the server drains the old ones.
            self._window_close_requested = True
            asyncio.create_task(self._send_virtual_closed(window.session_id, b.VirtualContainerCloseCause.SERVER_REQUESTED))

    async def wait_for_virtual_open(self, *, timeout: float = 15) -> ContainerWindow:
        """Return a current or forthcoming virtual window opened by the server."""
        if not _supports_feature(self.packets.protocol.number, "virtual_containers"):
            raise RuntimeError("virtual containers require protocol 2259")
        if self.window is not None and self.window.session_id is not None and not self._window_close_requested:
            return self.window
        b = self.packets.protocol.binding
        window = None

        def matches(raw):
            nonlocal window
            packet = self.packets.protocol.decode(raw)
            if (self.window is not None and self.window.session_id == int(packet.session_id)
                    and not self._window_close_requested):
                window = self.window
                return True
            return False

        await self.packets.wait_for_packet(b.VirtualContainerOpenPacket.ID, timeout=timeout, match=matches)
        return window

    def _on_packet(self, raw) -> None:
        b = self.packets.protocol.binding
        if _supports_feature(self.packets.protocol.number, "virtual_containers"):
            if raw.packet_id == b.VirtualContainerOpenPacket.ID:
                self._on_virtual_open(self.packets.protocol.decode(raw))
                return
            if raw.packet_id == b.VirtualContainerClosePacket.ID:
                self._on_virtual_close(self.packets.protocol.decode(raw))
                return
        if raw.packet_id == b.DisconnectPacket.ID:
            self._on_reader_end(None)
        elif raw.packet_id == b.ChangeDimensionPacket.ID:
            self._dimension = int(self.packets.protocol.decode(raw).dimension_id)
            self._set_window(None)
        elif raw.packet_id == b.ContainerOpenPacket.ID:
            window = self._decode_open(raw)
            self._set_window(window)
            block_name = self._window_open_block_name = self._observed_window_block_name(window)
            workstation_blocks = _CURSOR_WORKSTATION_BLOCKS.get(window.container_type)
            if (workstation_blocks is not None and self.packets.protocol.number == 2225
                    and window.entity_unique_id == -1 and self.inventory is not None and self._blocks is not None
                    and not self._blocks._custom_blocks
                    and int(b.ContainerID.FIRST) <= window.container_id <= int(b.ContainerID.LAST)
                    and (workstation_name := self._current_window_block_name(window)) in workstation_blocks):
                self._window_open_block_name = workstation_name
                workstation = self._storage_block_observation = _StorageBlockObservation()
                # The native cursor description can precede the workstation contents.
                self.inventory._set_cursor_window(window)

                def observe_workstation(name):
                    if name is not None and name not in workstation_blocks:
                        workstation.replaced = True
                        if self.inventory._cursor_window is window:
                            self.inventory._set_cursor_window(None)

                self._watch_transfer_block(window.position, observe_workstation)
            if block_name == "minecraft:chest":
                # The UI cursor may arrive before the chest's full layout.
                if self.inventory is not None and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"):
                    self.inventory._set_cursor_window(window)
            if block_name in _PAIRED_CHEST_BLOCKS:
                facing = self._chest_facing(window.position, name=block_name)
                halves = self._verified_chest_halves(window.position, facing, name=block_name)
                if halves is not None:
                    self._window_chest_halves = halves
                    self._watch_paired_chest(halves)
            if (_storage_window_domain(block_name) is not None
                    and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")):
                storage = self._storage_block_observation = _StorageBlockObservation()

                if block_name in _FIXED_STORAGE_BLOCKS or block_name == _TRAPPED_CHEST:
                    self._watch_fixed_storage_block(window.position, block_name, storage)
                else:
                    def observe_target(current_name):
                        if current_name is not None and current_name != block_name:
                            storage.replaced = True

                    self._watch_transfer_block(window.position, observe_target)
            if self._entities is not None:
                actor = self._entities._get_by_unique_id(window.entity_unique_id)
                entity = _observed_entity_container(self._entities, actor)
                if entity is not None and (
                    entity.actor_type == _CHEST_BOAT or entity.slot_count(window) is not None
                    or (window.container_type == "CONTAINER"
                        and entity.actor_type not in (_HOPPER_MINECART, *_EQUIPMENT_ANIMALS))
                ):
                    self._entity_container = entity
        elif raw.packet_id == b.UpdateTradePacket.ID:
            packet = self.packets.protocol.decode(raw)
            window = ContainerWindow(
                int(packet.container_id), "TRADE", None,
                int(packet.entity_unique_id),
            )
            # Do not replace a matching ContainerOpen window's actual position
            # or initial slots when its server quote arrives or refreshes.
            current = self.window
            if (current is None or current.container_id != window.container_id
                    or current.container_type != "TRADE"
                    or current.entity_unique_id != window.entity_unique_id):
                self._set_window(window)
        elif raw.packet_id == b.UpdateEquipPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if packet.type == b.ContainerType.HORSE:
                window = ContainerWindow(
                    int(packet.container_id), "HORSE", None, int(packet.entity_unique_id),
                )
                self._set_window(window)
                if self._entities is not None:
                    actor = self._entities._get_by_unique_id(window.entity_unique_id)
                    if actor is not None and actor.actor_type in _PACK_ANIMALS:
                        self._entity_container = _observed_entity_container(self._entities, actor)
                        self._pack_animal_saddle = (self.packets.protocol.number == 2225
                                                    and _declares_pack_animal_saddle(packet.data))
                    elif actor is not None and actor.actor_type == _LLAMA and _declares_llama_carpet(packet.data):
                        state = self._entities._observed_llama_inventory(actor.runtime_id)
                        if state is not None and state.slot_count() is not None:
                            self._llama_equipment_layout = state
        elif raw.packet_id == b.SetActorDataPacket.ID:
            entity = self._entity_container
            if entity is None or entity.actor_type not in _PACK_ANIMALS or self.packets.protocol.number != 2225:
                return
            packet = self.packets.protocol.decode(raw)
            if int(packet.id) != entity.runtime_id or not entity.is_visible():
                return
            bit = int(b.ActorFlags.CHESTED)
            word = _player_flag_words(packet.packed_items.data, b)[bit // 64]
            if word is None:
                return
            chested = bool(word & (1 << (bit % 64)))
            if self._window_slot_count is None:
                self._pack_animal_chested_before_contents = chested
            elif chested != (self._window_slot_count == _PACK_ANIMAL_SLOT_COUNT):
                # Keep the window readable until a fresh equipment announcement matches the new layout.
                self._entity_container = None
        elif raw.packet_id == b.InventoryContentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            window = self.window
            anvil = self._anvil_wire_slots(int(packet.inventory_id))
            if anvil is not None:
                if self._slots is None:
                    self._slots = {}
                before = {} if self._slot_observers else None
                for wire_index, logical in anvil.items():
                    item = packet.slots[wire_index] if wire_index < len(packet.slots) else None
                    self._set_anvil_slot(logical, item, before)
                self._notify_slot_changes(window, before)
            elif window is not None and int(packet.inventory_id) == window.container_id:
                count = len(packet.slots)
                if window.session_id is not None and count != self._window_slot_count:
                    # Virtual capacity is declared by the open packet and cannot change.
                    return
                if self._llama_equipment_layout is not None and count != self._llama_equipment_layout.slot_count():
                    self._llama_equipment_layout = None
                # The native equipment announcement has size zero with or without a chest.
                if self._entity_container is not None and self._entity_container.actor_type in _PACK_ANIMALS:
                    if count not in _PACK_ANIMAL_EQUIPMENT_SIZES:
                        return
                    previous_width = self._window_slot_count
                    reported_chested = self._pack_animal_chested_before_contents
                    if ((previous_width is not None and previous_width != count)
                            or (reported_chested is not None and reported_chested != (count == _PACK_ANIMAL_SLOT_COUNT))):
                        self._entity_container = None
                    self._pack_animal_chested_before_contents = None
                before = (self._slots or {}) if self._slot_observers else None
                if self._window_slot_count != count:
                    if (self._window_slot_count is not None
                            and (window.container_type == "CONTAINER" or window.container_type in _CURSOR_WORKSTATION_BLOCKS)
                            and self.inventory is not None and self.inventory._cursor_window is window):
                        self.inventory._set_cursor_window(None)
                    if self._window_slot_count == 54 and self._window_chest_halves is not None:
                        self._window_chest_pair_changed = True
                    if (self._window_slot_count == 27 and self._window_open_block_name in _FIXED_STORAGE_BLOCKS
                            and self._storage_block_observation is not None):
                        self._storage_block_observation.layout_changed = True
                    self._layout_token = object()
                    self._window_slot_count = count
                self._slots = dict(enumerate(packet.slots))
                self._unconfirmed_transfer_slots.difference_update(self._slots)
                for index, item in self._slots.items():
                    self._observe_transfer_slot(index, item)
                self._slots_updated.set()
                self._notify_slot_changes(window, before, complete=True)
        elif self._progress is not None and raw.packet_id == b.ContainerSetDataPacket.ID:
            packet = self.packets.protocol.decode(raw)
            progress = self._progress
            fields = _BREWING_FIELDS if isinstance(progress, BrewingProgress) else _FURNACE_FIELDS
            field = fields.get(int(packet.id))
            if field is not None and int(packet.container_id) == progress.window.container_id:
                updated = replace(progress, **{field: int(packet.value)})
                self._progress = updated
                # Resolve here, before another packet can advance the current snapshot.
                for waiter in self._progress_waiters:
                    if not waiter.done():
                        waiter.set_result(replace(updated))
                self._progress_waiters.clear()
                if isinstance(updated, FurnaceProgress) and self._furnace_progress_observers:
                    self._notify_furnace_progress(updated)
        elif raw.packet_id == b.InventorySlotPacket.ID:
            packet = self.packets.protocol.decode(raw)
            window = self.window
            before = {} if self._slot_observers else None
            self._observe_window_slot(packet.inventory_id, packet.slot, packet.item, before)
            self._notify_slot_changes(window, before)
        elif raw.packet_id == b.InventoryTransactionPacket.ID:
            window = self.window
            if window is not None and (window.container_type == "HORSE" or window.session_id is not None):
                return
            packet = self.packets.protocol.decode(raw)
            before = {} if self._slot_observers else None
            transaction = getattr(packet.variant_transaction, "transaction", None)
            for action in getattr(transaction, "actions", ()):
                source = action.source
                if source.type.name == "CONTAINER_INVENTORY" and source.container_id is not None:
                    self._observe_window_slot(source.container_id, action.slot, action.to_item_descriptor, before)
            self._notify_slot_changes(window, before)
        elif raw.packet_id == b.ContainerClosePacket.ID:
            packet = self.packets.protocol.decode(raw)
            if self.window is not None and self._matches_close(self.window, packet):
                self._set_window(None)
                if packet.server_initiated_close:
                    # A server-originated close is acknowledged with the same
                    # window ID, window type and flag.
                    asyncio.create_task(self.packets.send(b.ContainerClosePacket(
                        container_id=packet.container_id,
                        container_type=packet.container_type,
                        server_initiated_close=True,
                    )))

    @property
    def slots(self) -> dict[int, object] | None:
        """Last server-supplied slots for the active window, or None before its content."""
        return None if self._slots is None else dict(self._slots)

    @property
    def furnace_progress(self) -> FurnaceProgress | None:
        return self._progress if isinstance(self._progress, FurnaceProgress) else None

    @property
    def brewing_progress(self) -> BrewingProgress | None:
        return self._progress if isinstance(self._progress, BrewingProgress) else None

    def subscribe_furnace_progress(self, callback: Callable[[FurnaceProgress], None]) -> Callable[[], None]:
        """Observe each supported report until the current furnace window closes or changes."""
        if self.furnace_progress is None:
            raise RuntimeError("no furnace window is open")
        token = object()
        self._furnace_progress_observers[token] = callback
        owner_ref = ref(self)

        def unsubscribe() -> None:
            owner = owner_ref()
            if owner is not None:
                owner._furnace_progress_observers.pop(token, None)

        return unsubscribe

    def _notify_furnace_progress(self, progress: FurnaceProgress) -> None:
        observers = self._furnace_progress_observers
        for token, callback in tuple(observers.items()):
            if token not in observers:
                continue
            try:
                callback(progress)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "furnace progress observer failed", "exception": error, "callback": callback,
                })

    async def wait_for_furnace_progress(self, *, timeout: float = 15) -> FurnaceProgress:
        if self.furnace_progress is None:
            raise RuntimeError("no furnace window is open")
        return cast(FurnaceProgress, await self._wait_for_progress(timeout))

    async def wait_for_brewing_progress(self, *, timeout: float = 15) -> BrewingProgress:
        if self.brewing_progress is None:
            raise RuntimeError("no brewing stand window is open")
        return cast(BrewingProgress, await self._wait_for_progress(timeout))

    async def _wait_for_progress(self, timeout: float) -> FurnaceProgress | BrewingProgress:
        waiter = asyncio.get_running_loop().create_future()
        self._progress_waiters.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await waiter
        finally:
            self._progress_waiters.discard(waiter)

    async def wait_for_slots(
        self, *, timeout: float = 15, _expected_window: ContainerWindow | None = None,
    ) -> dict[int, object]:
        """Wait for authoritative contents of this window, not a client prediction."""
        window = self.window if _expected_window is None else _expected_window
        if window is None:
            raise RuntimeError("no container window is open")
        async with asyncio.timeout(timeout):
            while self.window is window:
                if self._slots is not None:
                    return dict(self._slots)
                self._slots_updated.clear()
                await self._slots_updated.wait()
        if _expected_window is not None:
            if self._unsubscribe is None:
                raise ConnectionError("connection ended before the chest contents arrived")
            raise _InventoryMoveNotSubmitted("window_changed")
        raise RuntimeError("container window closed or changed before its contents arrived")

    def _block_click_packet(self, position, blocks, *, face, click_pos, origin):
        b = self.packets.protocol.binding
        x, y, z = origin
        observed = blocks.observed_block(position)
        runtime_id = 0 if observed is None or observed.runtime_id is None else observed.runtime_id
        px, py, pz = position
        if click_pos is None:
            dx, dy, dz = FACE_OFFSETS.get(face, (0, 0, 0))
            click_pos = (0.5 + dx * 0.5, 0.5 + dy * 0.5, 0.5 + dz * 0.5)
        cx, cy, cz = click_pos
        if (isinstance(blocks, Blocks) and blocks._survival_touch
                and not blocks.block_use_in_range(position, (px + cx, py + cy, pz + cz), eye=origin)):
            raise _BlockUseOutOfRange("block interaction is out of reach")
        slot = self.inventory.selected_slot
        transaction = b.ItemUseInventoryTransaction(
            transaction=b.InventoryTransaction(actions=[]),
            action_type=b.ItemUseInventoryTransaction.ActionType.PLACE,
            trigger_type=b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT,
            pos=b.BlockPos(x=px, y=py, z=pz),
            face=face, slot=slot, hand=b.HandSlot.MAINHAND,
            item=self.inventory.item_or_empty(slot),
            from_pos=b.Vec3(x=x, y=y, z=z),
            click_pos=b.Vec3(x=cx, y=cy, z=cz),
            target_block_id=runtime_id,
            client_predicted_result=b.ItemUseInventoryTransaction.PredictedResult.SUCCESS,
            client_cooldown_state=b.ItemUseInventoryTransaction.ClientCooldownState.OFF,
        )
        return b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            legacy_set_item_slots=None, variant_transaction=transaction,
        )

    async def click_block(
        self, position: tuple[int, int, int], blocks, *, face: int,
        click_pos: tuple[float, float, float] | None = None,
        _before_send: Callable[[], None] | None = None,
        _passage_owner: _PassageObservation | None = None,
    ) -> None:
        """Submit a single use-on transaction after position synchronization."""
        px, py, pz = position
        packet = self._block_click_packet(position, blocks, face=face, click_pos=click_pos,
                                          origin=self.movement.input_position)
        guard_passage = isinstance(blocks, Blocks) and (self.packets.protocol.number == 2225 or bool(blocks._passage_clicks))
        if not guard_passage and _before_send is None:
            await self.packets.send(packet)
            return
        dimension = blocks.dimension_id if guard_passage else None
        ordinary_watch = None

        def before_send():
            nonlocal ordinary_watch
            if guard_passage:
                current_dimension = blocks.dimension_id
                if blocks._passage_clicks.get((current_dimension, (px, py, pz))) is not _passage_owner:
                    raise _PassageClickUnavailable("this passage already has an unresolved click")
                if _passage_owner is None and (target := _direct_passage_target(blocks, (px, py, pz))) is not None:
                    if current_dimension != dimension:
                        raise _PassageClickUnavailable("passage observation changed before the click")
                    ordinary_watch = _PassageObservation(blocks, *target)
                    ordinary_watch.arm(ordinary_watch.current())
            if _before_send is not None:
                _before_send()
            if ordinary_watch is not None:
                ordinary_watch.submitted = True

        try:
            await self.packets.send(packet, _before_send=before_send)
        finally:
            if ordinary_watch is not None:
                ordinary_watch.release()

    def _capture_workbench_input(self, blocks, position, face) -> Callable[[], None]:
        eye, read_current = self.movement._capture_stationary_block_input(blocks)
        dimension = blocks.dimension_id
        point = tuple(value + 0.5 + 0.499 * offset for value, offset in zip(position, FACE_OFFSETS[face]))

        def require_anchor():
            valid, feet = read_current()
            if (not valid or blocks.dimension_id != dimension
                    or feet is None or blocks._level_walk_clearance(feet, feet) is not True):
                raise RuntimeError("workbench input anchor is no longer a supported stationary pose")
            ray = blocks._raycast_public_towards(eye, point, blocks.ordinary_block_use_selection_range)
            if (not blocks._use_position_in_range(eye, position)
                    or (ray.status, ray.dimension_id, ray.position, ray.face) != ("hit", dimension, position, face)
                    or getattr(blocks.observed_block_state(position), "name", None) != "minecraft:crafting_table"):
                raise RuntimeError("workbench input anchor lost its target sightline")

        require_anchor()
        return require_anchor

    def _require_workbench_input_anchor(self) -> None:
        if self._workbench_input_anchor is not None:
            self._workbench_input_anchor()

    async def open(
        self, position: tuple[int, int, int], blocks, *, face: int = 1, timeout: float = 15,
        _click_pos: tuple[float, float, float] | None = None,
        _before_click: Callable[[], None] | None = None,
        _on_observed: Callable[[ContainerWindow], None] | None = None,
        _observe_target: bool = False,
        _expected_type: str | None = None,
        _anchor_input: bool = False,
    ) -> ContainerWindow:
        """Return only after BDS sends ContainerOpenPacket for the clicked block."""
        position = (int(position[0]), int(position[1]), int(position[2]))
        typed = _expected_type is not None
        if _anchor_input and (_expected_type != "WORKBENCH" or face not in FACE_OFFSETS):
            raise ValueError("anchor_input requires an explicit workbench and a valid block face")
        owns_window = _on_observed is not None or typed
        layout = self._layout_token
        if typed and (not _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")
                      or timeout is None or not isfinite(timeout) or timeout <= 0):
            raise ValueError("typed container open requires a supported protocol and a positive finite timeout")

        def require_unoccupied():
            if (self._unsubscribe is None or self.window is not None or self._layout_token is not layout
                    or self._entity_opening or self._inventory_open is not None):
                raise _InventoryMoveNotSubmitted("window_changed")

        if typed:
            require_unoccupied()
        # The server's open packet has no request ID, so an owned open needs an exclusive click.
        if self._owned_block_opening or (owns_window and self._block_open_requests):
            raise _InventoryMoveNotSubmitted("window_busy")
        self._block_open_requests += 1
        self._owned_block_opening = owns_window
        try:
            return await self._open_block(position, blocks, face, timeout, _click_pos, _before_click, _on_observed,
                                          observe_target=_observe_target, expected_type=_expected_type,
                                          require_unoccupied=require_unoccupied if typed else None,
                                          anchor_input=_anchor_input)
        finally:
            self._block_open_requests -= 1
            self._owned_block_opening = False

    async def _open_block(self, position, blocks, face, timeout, click_pos, _before_click, _on_observed, *,
                          observe_target, expected_type=None, require_unoccupied=None, anchor_input=False):
        owns_window = _on_observed is not None or expected_type is not None
        owned_type = expected_type or "CONTAINER"
        label = "workbench" if expected_type is not None else "chest"
        protocol = self.packets.protocol
        b = protocol.binding
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        observe_target = observe_target and _supports_feature(protocol.number, "ordinary_survival_actions")
        epoch = self.movement._dimension_epoch if observe_target else None

        def same_dimension():
            return epoch is None or self.movement._dimension_epoch == epoch

        def require_dimension():
            if not same_dimension():
                raise ColumnCoverageInvalidated("dimension_changed")

        def placeholder(block):
            return (block is not None and blocks.hashed_runtime_ids
                    and block.runtime_id == HASHED_UNKNOWN_RUNTIME_ID)

        def unresolved(block):
            return block is None or block.runtime_id is None or placeholder(block)

        await self.movement.wait_for_position_sync(timeout)
        require_dimension()
        requestable = None
        if observe_target and unresolved(blocks.observed_block(position)):
            requestable = blocks._requestable_column(position)
        if requestable is not None:
            def same_column():
                return blocks._requestable_column(position) is requestable

            def require_column():
                require_dimension()
                if not same_column():
                    raise ColumnCoverageInvalidated("unloaded")

            def terrain_changed(raw):
                return (raw.packet_id == b.DisconnectPacket.ID or not same_dimension()
                        or not same_column() or not unresolved(blocks.observed_block(position)))

            terrain_packets = (
                b.SubChunkPacket.ID, b.LevelChunkPacket.ID, b.UpdateBlockPacket.ID, b.UpdateSubChunkBlocksPacket.ID,
                b.NetworkChunkPublisherUpdatePacket.ID, b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID,
            )
            try:
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    # Coverage can describe an old section without the target's primary layer.
                    terrain = asyncio.create_task(self.packets.wait_for_packet(
                        terrain_packets, timeout=None, match=terrain_changed,
                    ))
                    try:
                        await asyncio.sleep(0)
                        require_column()
                        if unresolved(blocks.observed_block(position)):
                            if deadline is not None and loop.time() >= deadline:
                                raise TimeoutError
                            await blocks.request_sub_chunk(position)
                            raw = await terrain
                            if raw.packet_id == b.DisconnectPacket.ID:
                                raise ConnectionError("server disconnected while observing the container target")
                        require_column()
                    finally:
                        terrain.cancel()
                        await asyncio.gather(terrain, return_exceptions=True)
                if deadline is not None:
                    timeout = max(0, deadline - loop.time())
            except TimeoutError:
                raise TimeoutError(f"target terrain at {position} was not observed before opening") from None
        submitted = False
        opened = None
        click_pose = None
        require_anchor = None

        def before_click():
            nonlocal submitted, require_anchor
            require_dimension()
            if observe_target:
                target = blocks.observed_block(position)
                if requestable is not None:
                    require_column()
                    if unresolved(target) or target.is_air is True:
                        raise RuntimeError(f"no observed container target at {position}; no click was sent")
                    if deadline is not None and loop.time() >= deadline:
                        raise TimeoutError("container open timed out before clicking")
                elif placeholder(target):
                    raise RuntimeError(f"no observed container target at {position}; no click was sent")
            if require_unoccupied is not None:
                require_unoccupied()
                if self.movement.input_position != click_pose:
                    raise RuntimeError("container click pose changed before submission")
                if getattr(blocks.observed_block_state(position), "name", None) != "minecraft:crafting_table":
                    raise RuntimeError("workbench target is not an observed crafting table")
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError("container open timed out before clicking")
            if _before_click is not None:
                _before_click()
            if anchor_input:
                require_anchor = self._capture_workbench_input(blocks, position, face)
            submitted = True

        def matches(raw):
            nonlocal opened
            if owns_window:
                if raw.packet_id != b.ContainerOpenPacket.ID:
                    return True
                if not submitted:
                    return False
                # The subscriber has installed this instance before the waiter runs.
                window = self.window
                if (window is not None and window.position == position and window.container_type == owned_type
                        and window.entity_unique_id == -1
                        and (expected_type is None or self._decode_open(raw) == window)):
                    opened = window
                    if require_anchor is not None:
                        # Bind in the reader before a caller can use the window,
                        # even if the opening coroutine is later cancelled.
                        self._workbench_input_anchor = require_anchor
                    if _on_observed is not None:
                        _on_observed(window)
                return True
            packet = self.packets.protocol.decode(raw)
            return (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z)) == position

        # Subscribe before submission: a local BDS can open the window in the same batch.
        packet_ids = b.ContainerOpenPacket.ID if not owns_window else (
            b.ContainerOpenPacket.ID, b.DisconnectPacket.ID, b.ChangeDimensionPacket.ID,
        )
        pending = asyncio.create_task(self.packets.wait_for_packet(
            packet_ids, timeout=timeout, match=matches,
        ))
        try:
            await asyncio.sleep(0)
            # Use the origin of the latest input, including any correction
            # received while registering the window waiter.
            guard_click = observe_target or owns_window or _before_click is not None
            if click_pos is None:
                dx, dy, dz = FACE_OFFSETS.get(face, (0, 0, 0))
                click_pos = (0.5 + dx * 0.5, 0.5 + dy * 0.5, 0.5 + dz * 0.5)
            point = tuple(axis + offset for axis, offset in zip(position, click_pos))
            if expected_type is None:
                await self.movement.look_at_and_wait(point)
            else:
                if await self.movement.look_at_and_wait(point, timeout=max(0, deadline - loop.time())) is None:
                    raise RuntimeError("container aim was superseded")
                click_pose = self.movement.input_position
            await self.click_block(position, blocks, face=face, click_pos=click_pos,
                                   _before_send=before_click if guard_click else None)
            if not owns_window:
                raw = await pending
                require_dimension()
                return self._decode_open(raw)
            raw = await asyncio.shield(pending)
            if raw.packet_id == b.DisconnectPacket.ID:
                raise ConnectionError(f"server disconnected while opening the {label}")
            if opened is None or (expected_type is not None and self.window is not opened):
                raise _InventoryMoveNotSubmitted("window_changed")
            return opened
        except asyncio.CancelledError as cancellation:
            if owns_window and submitted:
                try:
                    # Settle an in-flight owned click before the operation cleans up.
                    await asyncio.shield(pending)
                except (Exception, asyncio.CancelledError) as error:
                    cancellation.add_note(f"{label} open unconfirmed after cancellation: {error!r}")
            raise
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            elif (observe_target or owns_window) and not pending.cancelled():
                pending.exception()

    async def open_entity(self, runtime_id: int, entities: Entities, *, timeout: float = 15) -> ContainerWindow:
        """Open an observed storage or equipment window and return the active server window."""
        if self._unsubscribe is None:
            raise ConnectionError("container session is closed")
        if self.window is not None or self._entity_opening:
            raise RuntimeError("a container window is open or opening")
        actor = entities.get(runtime_id)
        target = _observed_entity_container(entities, actor)
        if target is None or (target.actor_type not in _ENTITY_CONTAINER_LAYOUTS
                              and target.actor_type not in _EQUIPMENT_ANIMALS):
            raise ValueError(
                "an observed chest minecart, hopper minecart, chest boat, horse, donkey, mule, or llama with a known identity is required"
            )
        b = self.packets.protocol.binding
        equipment = target.actor_type in _EQUIPMENT_ANIMALS
        sneak_target = (target.actor_type.removeprefix("minecraft:") if equipment
                        else "chest boat" if target.actor_type == _CHEST_BOAT else None)
        move = self.movement
        generation = move._pose_generation if sneak_target else None
        layout = self._layout_token
        submitted = False
        opened = None

        def require_target():
            target.require_visible()
            if target.actor_type == _LLAMA:
                state = entities._observed_llama_inventory(runtime_id)
                if state is None or state.tamed is not True or state.baby is not False:
                    raise ValueError("the server must identify an adult tamed llama")
            if sneak_target and move._pose_generation != generation:
                raise RuntimeError(f"player pose changed generation while opening the {sneak_target}")

        def require_sneak_input():
            if not move._sneaking:
                raise RuntimeError(f"hold sneak to open a {sneak_target}")
            if equipment and entities.vehicle() is not None:
                raise RuntimeError(f"opening a {sneak_target} equipment window requires leaving the vehicle")
            held = self.inventory.held_item
            item = held.observed_item
            # A server equipment correction can precede the matching inventory update.
            equipped = self.inventory._damage_descriptors.get((None, held.slot))
            if (item is None or item.item_id != 0 or item.count != 0 or held.predicted_count is not None
                    or (equipped is not None and (equipped.id != 0 or equipped.stack_size != 0))
                    or self.inventory._main_transfer_slot_is_unconfirmed(held.slot)
                    or self.inventory._requests_for_endpoints(((None, held.slot),))):
                raise RuntimeError(f"opening a {sneak_target} requires an observed empty main hand")

        def confirmed_sneaking(_raw=None):
            require_target()
            require_sneak_input()
            return move._actor_flag(b.ActorFlags.SNEAKING) is True

        def before_send(slot, item):
            nonlocal submitted
            require_target()
            if self.window is not None or (sneak_target and self._layout_token is not layout):
                raise RuntimeError("a container window opened before the interaction")
            if sneak_target:
                if not confirmed_sneaking():
                    raise RuntimeError(f"the server no longer confirms the player's {sneak_target} sneak pose")
                if slot != self.inventory.selected_slot or item.id or item.stack_size:
                    raise RuntimeError(f"the selected main hand changed before the {sneak_target} interaction")
            submitted = True

        async def interact():
            if sneak_target and not confirmed_sneaking():
                await self.packets.wait_for_packet(b.SetActorDataPacket.ID, timeout=None, match=confirmed_sneaking)
            await entities.interact(move, self.inventory, runtime_id, _before_send=before_send)

        def matches(raw):
            nonlocal opened
            if raw.packet_id == b.DisconnectPacket.ID:
                raise ConnectionError("server disconnected while opening the entity container")
            if raw.packet_id == b.ChangeDimensionPacket.ID:
                raise RuntimeError("dimension changed while opening the entity container")
            require_target()
            packet_id = raw.packet_id
            if packet_id == b.UpdateEquipPacket.ID:
                if self.packets.protocol.decode(raw).type != b.ContainerType.HORSE:
                    return False
            elif packet_id != b.ContainerOpenPacket.ID and not (equipment and packet_id == b.UpdateTradePacket.ID):
                return False
            if not submitted:
                if sneak_target:
                    raise RuntimeError("a container window opened before the interaction")
                return False
            window = self.window
            if equipment:
                matching = (packet_id == b.UpdateEquipPacket.ID and window is not None
                            and window.container_type == "HORSE" and window.entity_unique_id == target.entity_id)
            else:
                matching = target.slot_count(window) is not None
            if not matching:
                raise RuntimeError("the server opened a different container")
            opened = window
            if not equipment:
                self._entity_container = target
            return True

        if target.actor_type == _LLAMA:
            require_target()
        if sneak_target:
            require_sneak_input()
        packet_ids = (b.ContainerOpenPacket.ID, b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID,
                      b.RemoveActorPacket.ID, b.AddActorPacket.ID, b.RespawnPacket.ID)
        if equipment:
            packet_ids += (b.UpdateEquipPacket.ID, b.UpdateTradePacket.ID)
        self._entity_opening = True
        tasks = []
        try:
            async with asyncio.timeout(timeout):
                pending = asyncio.create_task(self.packets.wait_for_packet(
                    packet_ids, timeout=None, match=matches,
                ))
                tasks.append(pending)
                await asyncio.sleep(0)
                interacting = asyncio.create_task(interact())
                tasks.append(interacting)
                done, _ = await asyncio.wait((pending, interacting), return_when=asyncio.FIRST_COMPLETED)
                if pending in done:
                    await pending
                await interacting
                await pending
                if opened is None or self.window is not opened:
                    raise RuntimeError("the entity container window closed or changed during open")
                require_target()
                if not equipment:
                    return opened
        finally:
            try:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._entity_opening = False
        # An unsolicited announcement remains observable. Bind the equipment only
        # after the requested interaction and its matching open have completed.
        if self.window is not opened:
            raise RuntimeError("the entity container window closed or changed during open")
        require_target()
        if target.actor_type in (_HORSE, _LLAMA):
            self._entity_container = target
        return opened

    async def open_inventory_screen(
        self, *, timeout: float = 15, _on_observed: Callable[[ContainerWindow], None] | None = None,
        _before_send: Callable[[], None] | None = None,
    ) -> ContainerWindow:
        """Open the player inventory UI and await BDS's ContainerOpen response."""
        caller_owned = _on_observed is None
        active = self._inventory_open
        if active is not None:
            if caller_owned or not active.caller_owned:
                raise RuntimeError("player inventory open already in progress")
            async with asyncio.timeout(timeout):
                borrowed = await asyncio.shield(active.completion)
            if borrowed is None or self.window is not borrowed:
                raise RuntimeError("pending player inventory window did not open")
            return borrowed

        request = _InventoryOpen(caller_owned, asyncio.get_running_loop().create_future())
        self._inventory_open = request
        b = self.packets.protocol.binding
        submitted = False
        observed = None
        confirmed = None

        def matches(raw):
            nonlocal observed
            if raw.packet_id == b.DisconnectPacket.ID:
                return True
            if not submitted:
                return caller_owned
            # The packet subscriber has installed this exact window before the waiter runs.
            window = self.window
            if window is None or window.container_type != "INVENTORY" or window != self._decode_open(raw):
                return caller_owned
            observed = window
            if _on_observed is not None:
                _on_observed(window)
            return True

        pending = asyncio.create_task(self.packets.wait_for_packet(
            (b.ContainerOpenPacket.ID, b.DisconnectPacket.ID), timeout=timeout, match=matches,
        ))
        try:
            await asyncio.sleep(0)
            packet = b.InteractPacket(
                action=b.InteractPacket.Action.OPEN_INVENTORY,
                target_id=self.inventory.player_id,
                pos=None,
            )
            if _before_send is None:
                submitted = True
                await self.packets.send(packet)
            else:
                def before_write():
                    nonlocal submitted
                    _before_send()
                    submitted = True

                await self.packets.send(packet, _before_send=before_write)
            reply = pending if caller_owned else asyncio.shield(pending)
            raw = await reply
            if raw.packet_id == b.DisconnectPacket.ID:
                raise ConnectionError("server disconnected while opening player inventory")
            # Keep the installed instance: callers pass it back for an
            # identity-scoped close. Decoding again would produce an equal
            # but unowned window and silently leave the server UI open.
            if observed is None or self.window is not observed or self._window_close_requested:
                raise RuntimeError("the player inventory window did not open or changed during open")
            confirmed = observed
            return confirmed
        except asyncio.CancelledError as cancellation:
            if _on_observed is not None and submitted:
                try:
                    # Settle an in-flight owned open within its original wait timeout.
                    await asyncio.shield(pending)
                except (Exception, asyncio.CancelledError) as error:
                    cancellation.add_note(f"player inventory open unconfirmed after cancellation: {error!r}")
            raise
        finally:
            try:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
            finally:
                self._inventory_open = None
                request.completion.set_result(confirmed)

    async def refresh_personal_inventory(self, *, timeout: float = 15, crafting=None) -> None:
        window = self.window
        workbench = crafting is not None and self._is_workbench_window(window)
        if (self.inventory is None or self._window_close_requested
                or not (workbench or self._is_personal_inventory_window(window))):
            raise RuntimeError("open a current protocol 2225 personal inventory window or workbench before refreshing")
        if workbench:
            await self.inventory._refresh_personal_inventory(
                window, timeout=timeout, grid_slots=_WORKBENCH_GRID_SLOTS,
                read_grid_slot=lambda slot: crafting._known_grid_slot(window, slot),
            )
        else:
            await self.inventory._refresh_personal_inventory(window, timeout=timeout)

    async def wait_for_close(self, *, timeout: float = 15, _expected_window: ContainerWindow | None = None):
        """Await the active window's server close packet, without requesting a close.

        Register the waiter before the server action. Returns a typed
        ContainerClosePacket or the matching virtual Confirmed packet.
        """
        window = self.window if _expected_window is None else _expected_window
        if window is None:
            raise RuntimeError("no container window is open")
        if self._unsubscribe is None:
            raise ConnectionError("container session ended before its close was observed")
        if self.window is not window:
            raise _WindowChangedBeforeClose("container window changed before its close was observed")
        b = self.packets.protocol.binding
        packet_ids = (b.ContainerClosePacket.ID, b.ContainerOpenPacket.ID, b.UpdateEquipPacket.ID,
                      b.UpdateTradePacket.ID, b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID)
        virtual = _supports_feature(self.packets.protocol.number, "virtual_containers")
        if virtual:
            packet_ids += (b.VirtualContainerOpenPacket.ID, b.VirtualContainerClosePacket.ID)

        def matches(raw):
            if raw.packet_id == b.DisconnectPacket.ID or self._unsubscribe is None:
                raise ConnectionError("container session ended before its close was observed")
            if raw.packet_id == b.ContainerClosePacket.ID:
                return self._matches_close(window, self.packets.protocol.decode(raw))
            if virtual and raw.packet_id == b.VirtualContainerClosePacket.ID:
                packet = self.packets.protocol.decode(raw)
                return (window.session_id == int(packet.session_id)
                        and packet.kind == b.VirtualContainerCloseKind.CONFIRMED
                        and self.window is not window)
            # The window observer has applied each announcement before this waiter.
            if self.window is not window:
                raise _WindowChangedBeforeClose("container window changed before its close was observed")
            return False

        raw = await self.packets.wait_for_packet(
            packet_ids, timeout=timeout, match=matches,
        )
        return self.packets.protocol.decode(raw)

    async def close_window(
        self, *, timeout: float = 15, _expected_window: ContainerWindow | None = None,
    ) -> ContainerWindow | None:
        """Request close; return after the same window's server close packet."""
        window = self.window
        if window is None or (_expected_window is not None and window is not _expected_window):
            return None
        b = self.packets.protocol.binding

        def before_send():
            if self._unsubscribe is None:
                raise ConnectionError("container session ended before its close was requested")
            if self.window is not window:
                raise _WindowChangedBeforeClose("container window changed before its close was requested")
            self._window_close_requested = True
            if self.inventory is not None and self.inventory._cursor_window is window:
                self.inventory._set_cursor_window(None)

        pending = asyncio.create_task(self.wait_for_close(
            timeout=timeout, _expected_window=window,
        ))
        try:
            # Register the observer before sending; BDS may reply immediately.
            await asyncio.sleep(0)
            if self._unsubscribe is None:
                raise ConnectionError("container session ended before its close was requested")
            if self.window is not window:
                return None
            if window.session_id is not None:
                if not self._window_close_requested:
                    def start_virtual_close():
                        if self._window_close_requested:
                            raise _VirtualCloseAlreadyRequested
                        before_send()

                    try:
                        await self._send_virtual_closed(
                            window.session_id, b.VirtualContainerCloseCause.USER_CLOSED,
                            before_send=start_virtual_close,
                        )
                    except _VirtualCloseAlreadyRequested:
                        pass
            else:
                container_type = (
                    int(window.container_type) if window.container_type.lstrip("-").isdigit()
                    else b.ContainerType[window.container_type]
                )
                await self.packets.send(b.ContainerClosePacket(
                    container_id=window.container_id,
                    container_type=container_type,
                    server_initiated_close=False,
                ), _before_send=before_send)
            await pending
            return window
        except _WindowChangedBeforeClose:
            if _expected_window is not None:
                return None
            raise
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            elif not pending.cancelled():
                pending.exception()

    async def take_from_container(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Take an observed container item; return the matching server verdict."""
        return await self._transfer(
            source_slot, destination_slot, amount, into_container=False, timeout=timeout
        )

    async def put_into_container(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Place an item into the open container; return the matching server verdict."""
        return await self._transfer(
            source_slot, destination_slot, amount, into_container=True, timeout=timeout
        )

    async def swap_cursor(self, slot: int, *, timeout: float = 15):
        if type(slot) is not int or not 0 <= slot < 54:
            raise ValueError("slot must be a chest slot within 0..53")
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")
        window = self.window
        width = self._ordinary_chest_width(window) if window is not None else None
        if (self.inventory is None or not _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")
                or width is None):
            raise RuntimeError("open an observed ordinary single or verified double chest before swapping the cursor")
        if slot >= width:
            raise ValueError(f"slot must be within 0..{width - 1} for this chest")
        return await self.inventory._swap_cursor_with_slot(window, slot, timeout=timeout, containers=self)

    async def swap_items(
        self, container_slot: int, other_slot: int, *, other_area: str = "container", timeout: float = 15,
        _window_check: Callable[[], bool] | None = None,
    ):
        if other_area not in ("container", "inventory"):
            raise ValueError("other_area must be 'container' or 'inventory'")
        other_is_container = other_area == "container"
        window = self.window
        entity = self._entity_container
        actor_type = entity.actor_type if entity is not None else None
        hopper = not other_is_container and actor_type == _HOPPER_MINECART
        cart = entity if hopper or actor_type == "minecraft:chest_minecart" else None
        opening_block = self._window_open_block_name
        storage_name = (opening_block if not other_is_container
                        and (opening_block in _FIXED_STORAGE_BLOCKS or opening_block == _TRAPPED_CHEST) else None)
        trapped = storage_name == _TRAPPED_CHEST

        def swap_width():
            if trapped:
                return self._trapped_chest_swap_width(window)
            if storage_name is not None:
                if not self._window_close_requested and self._storage_window_is_current(window, storage_name):
                    return 27
                return None
            if cart is None:
                return self._ordinary_chest_width(window) if window is not None else None
            if self.window is window and self._entity_container is cart and not self._window_close_requested:
                return self._observed_cart_swap_width(window, cart)
            return None

        width = swap_width()
        chest_size = width if width is not None else 54
        other_size = chest_size if other_is_container else _MAIN_INVENTORY_SIZE
        if cart is not None:
            chest = cart.actor_type.removeprefix("minecraft:").replace("_", " ")
        else:
            chest = "storage" if storage_name is not None else "single chest" if chest_size == 27 else "chest"
        if type(container_slot) is not int or not 0 <= container_slot < chest_size:
            raise ValueError(f"container_slot must be a {chest} slot within 0..{chest_size - 1}")
        if type(other_slot) is not int or not 0 <= other_slot < other_size:
            raise ValueError(f"other_slot must be within 0..{other_size - 1} for {other_area}")
        if other_is_container and container_slot == other_slot:
            raise ValueError("container swap slots must be distinct")
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")

        ordinary_chest = opening_block == "minecraft:chest" and cart is None
        supported = (self.packets.protocol.number == 2225 or (ordinary_chest
                     and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")))
        if not supported or width is None:
            message = ("open an observed ordinary single chest with all 27 slots "
                       "or a verified double chest with all 54 slots before swapping. "
                       "A swap can also use a bound chest minecart with all 27 slots")
            if not other_is_container:
                message += (" Inventory swaps can also use an observed trapped chest or verified double trapped chest, "
                            "an observed barrel, shulker box or personal ender chest with all 27 slots, "
                            "or a bound hopper minecart with all 5 slots")
            raise RuntimeError(message)
        layout = self._layout_token

        def window_is_current():
            return self._layout_token is layout and swap_width() == width

        inventory = self.inventory
        storage_domain = _storage_window_domain(storage_name) or "LEVEL_ENTITY_CONTAINER"
        domains = storage_domain, storage_domain if other_is_container else _PLAYER_CONTAINERS[0]
        indices = container_slot, other_slot

        def container_endpoint(index):
            return ((cart.instance, index) if cart is not None
                    else self._block_transfer_endpoint(index, domain=storage_domain))

        endpoints = (container_endpoint(container_slot), container_endpoint(other_slot)
                     if other_is_container else (None, other_slot))
        if None in endpoints:
            raise RuntimeError("could not identify the container swap slots")
        main_endpoint = None if other_is_container else endpoints[1]

        def observed_storage_endpoint():
            current_window = self.window
            if hopper:
                current_cart = self._entity_container
                if (current_cart is not None and current_cart.instance is cart.instance
                        and self._observed_cart_swap_width(current_window, current_cart) == width):
                    return endpoints[0]
                return None
            if storage_observation is None or current_window is None:
                return None
            if storage_observation.replaced and observed_storage_name != _ENDER_CHEST:
                return None
            source = endpoints[0]
            index = container_slot
            if trapped:
                if self._trapped_chest_swap_width(current_window, observing=True) is None:
                    return None
                halves = self._observed_paired_chest_halves(current_window)
                index = source.local_slot
                if halves is not None:
                    if source.half not in halves:
                        return None
                    index += 27 * halves.index(source.half)
            elif observed_storage_name == "minecraft:chest":
                if self._ordinary_chest_width(current_window, observing=True) != 27:
                    return None
            elif not self._storage_window_layout_is_bound(current_window, observed_storage_name):
                return None
            current = self._block_transfer_endpoint(index, observing=True)
            return current if current is not None and source.matches(current) else None

        def read_slot(endpoint, *, confirmed=False):
            if isinstance(endpoint, _BlockTransferEndpoint):
                if confirmed and self._transfer_slot_is_unconfirmed(endpoint.slot, endpoint):
                    return None
                return self._slots.get(endpoint.slot)
            owner, index = endpoint
            if owner is None:
                return inventory._known_main_transfer_slot(index) if confirmed else inventory._slots.get(index)
            if confirmed and (self._transfer_slot_is_unconfirmed(index, None)
                              or inventory._swap_slots_need_observation((endpoint,))):
                return None
            return self._slots.get(index)

        if inventory._requests_for_endpoints(endpoints):
            raise RuntimeError("a container swap slot has an unsettled item-stack request")
        originals = tuple(read_slot(endpoint, confirmed=True) for endpoint in endpoints)
        if any(not _valid_transfer_stack(item) or not item.id for item in originals):
            raise RuntimeError("container swap requires two observed occupied slots with valid stack network IDs")
        snapshots = tuple(map(_stack_snapshot, originals))
        damages = (None, None)
        swap_tool = None
        if snapshots[0].item_id == snapshots[1].item_id:
            tool = self._item_names.get(snapshots[0].item_id)
            if (self.packets.protocol.number == 2225 and not other_is_container
                    and width == 27 and STACK_LIMITS.get(tool) == 1
                    and (opening_block in ("minecraft:chest", _BARREL) and tool in _PLAIN_TOOL_SWAP_NAMES
                         or trapped and tool == _IRON_PICKAXE)):
                max_damage = _anvil_catalogue()[0][tool]["durability"]
                damages = tuple(_plain_tool_damage(item, max_damage) for item in snapshots)
                swap_tool = tool
            if None in damages or damages[0] == damages[1]:
                raise ValueError("container swap slots must contain different item types")
        if snapshots[0].net_id == snapshots[1].net_id:
            raise RuntimeError("container swap requires distinct stack network IDs")
        reserve_repeated = main_endpoint is not None and (cart is not None or storage_name is not None or swap_tool is not None)
        observed_storage_name = opening_block if swap_tool is not None else storage_name
        storage_observation = (_StorageBlockObservation() if trapped
                               else self._storage_block_observation if observed_storage_name is not None else None)

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        source, destination = (
            cereal.SlotInfoData(full_container_name=b.FullContainerName(name=b.ContainerEnumName[domain]),
                                slot=index, net_id_variant=item.net_id)
            for domain, index, item in zip(domains, indices, snapshots, strict=True)
        )
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.SwapActionData(source=source, destination=destination)],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observations = {}
        expected = dict(zip(endpoints, snapshots, strict=True))
        exchanged = dict(zip(endpoints, reversed(snapshots), strict=True))
        observed_exchange = set()
        conflicted = False

        def at_write():
            if not window_is_current() or (_window_check is not None and not _window_check()):
                raise _InventoryMoveNotSubmitted("container swap window changed before submission")
            own = inventory._pending_requests[request_id]
            if any(pending is not own for pending in inventory._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("a container swap slot has an unsettled item-stack request")
            for endpoint, original, snapshot in zip(endpoints, originals, snapshots, strict=True):
                current = read_slot(endpoint, confirmed=True)
                if current is not original or _stack_snapshot(current) != snapshot:
                    raise _InventoryMoveNotSubmitted("container swap slots changed before submission")
            if swap_tool is not None and (self._item_names.get(snapshots[0].item_id) != swap_tool
                                          or STACK_LIMITS.get(swap_tool) != 1):
                raise _InventoryMoveNotSubmitted("container swap item registry changed before submission")
            if storage_observation is not None and observed_storage_name != _ENDER_CHEST:
                # The block still matters to this verdict after the authorizing window closes.
                own.on_retired = self._watch_fixed_storage_block(
                    endpoints[0].half, observed_storage_name, storage_observation, window_bound=False,
                )
            # Once submitted, each endpoint needs its own evidence before reuse.
            inventory._unconfirmed_swap_slots.update(endpoints)

        def mark_conflict():
            nonlocal conflicted
            conflicted = True

        def observe(endpoint, item):
            if endpoint != main_endpoint and not (window_is_current() or observed_storage_endpoint() is not None):
                return
            snapshot = _stack_snapshot(item)
            previous = observations.get(endpoint, expected[endpoint])
            if previous != expected[endpoint] and previous != snapshot:
                mark_conflict()
            observations[endpoint] = snapshot
            if snapshot == exchanged[endpoint]:
                observed_exchange.add(endpoint)
            elif reserve_repeated and snapshot == expected[endpoint] and endpoint not in observed_exchange:
                # A pre-swap repeat cannot settle a mixed exchange, even if its window then closes.
                inventory._unconfirmed_swap_slots.add(endpoint)

        def apply(response):
            window_current = window_is_current()
            if response.result.name != "SUCCESS" or (not window_current and main_endpoint is None):
                return
            receipts = tuple(
                _exchange_receipt(response, _PLAYER_CONTAINERS if (cart is not None or storage_name is not None)
                                  and domain == _PLAYER_CONTAINERS[0]
                                  else (domain,), index, required_name=domain)
                for domain, index in zip(domains, indices, strict=True)
            )
            verified = tuple(
                _stack_snapshot(opposite) == transferred and receipt is not None
                and receipt.amount == transferred.count and receipt.item_stack_net_id is not None
                and int(receipt.item_stack_net_id.raw_id) == transferred.net_id
                and (damage is None or receipt.durability_correction == damage)
                for opposite, transferred, receipt, damage in zip(
                    originals[::-1], snapshots[::-1], receipts, damages[::-1], strict=True,
                )
            )
            # A main slot remains owned by this inventory after the storage window changes.
            observed_storage = observed_storage_endpoint() if verified[0] else None
            current = tuple(read_slot(endpoint) if window_current or endpoint == main_endpoint else None
                            for endpoint in endpoints)
            if not window_current and observed_storage is not None:
                current = read_slot(observed_storage), current[1]
            latest = tuple(map(_stack_snapshot, current))
            # An unchanged report can clear the pending mark before the receipt disproves it.
            # A witnessed exchange followed by another report establishes a different ordering.
            inventory._unconfirmed_swap_slots.update(
                endpoint for endpoint, item, original, snapshot, confirmed in zip(
                    endpoints, current, originals, latest, verified, strict=True,
                ) if (confirmed and snapshot == expected[endpoint] and endpoint not in observed_exchange
                      and (endpoint in observations or item is not original))
            )
            if not window_current or conflicted or not all(verified):
                return
            if storage_name is not None or hopper or swap_tool is not None:
                groups = response.containers or ()
                if len(groups) != 2 or any(len(group.slots) != 1 for group in groups):
                    return
            updates = []
            for endpoint, item, original, snapshot, opposite, receipt in zip(
                endpoints, current, originals, latest, originals[::-1], receipts, strict=True,
            ):
                if snapshot == exchanged[endpoint]:
                    continue
                if endpoint in observations or item is not original or snapshot != expected[endpoint]:
                    return
                updates.append((endpoint, _response_item(b, opposite, opposite, receipt)))
            before = {} if self._slot_observers else None
            for endpoint, updated in updates:
                if isinstance(endpoint, _BlockTransferEndpoint):
                    self._write_window_correction(endpoint.slot, updated, before)
                elif endpoint[0] is None:
                    inventory._set_slot(endpoint[1], updated)
                else:
                    self._write_window_correction(endpoint[1], updated, before)
            inventory._unconfirmed_swap_slots.difference_update(endpoints)
            self._notify_slot_changes(window, before)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _endpoints=frozenset(endpoints), _at_write=at_write,
            _range_step=True, _exclusive_exchange=True, _on_unconfirmed=mark_conflict, _on_slot_observed=observe,
            _on_failed_submission=mark_conflict,
        )

    def preview_anvil(
        self, new_name: str | None, item_names: Mapping[int, str], *, game_mode,
    ) -> AnvilPreview | None:
        _validate_anvil_name(new_name)
        protocol = self.packets.protocol
        if not _supports_feature(protocol.number, "preview_anvil") or game_mode != protocol.binding.GameType.SURVIVAL:
            return None
        window, slots = self.window, self._slots
        if window is None or window.container_type != "ANVIL" or slots is None:
            return None
        if not self._unconfirmed_transfer_slots.isdisjoint(_ANVIL_SLOTS):
            return None
        primary = _stack_snapshot(slots.get(1))
        material = _stack_snapshot(slots.get(2))
        if primary is None or not primary.item_id or material is None:
            return None
        if not material.item_id:
            material = None
        primary_name = item_names.get(primary.item_id)
        material_name = None if material is None else item_names.get(material.item_id)
        if primary_name is None or (material is not None and material_name is None):
            return None
        return _estimate_anvil(primary, primary_name, material, material_name, new_name)

    async def apply_anvil(
        self, destination_slot: int, new_name: str | None, *,
        material_count: int | None = None, timeout: float, check_game_mode: Callable[[], None],
    ):
        """Commit the staged anvil inputs and return the BDS verdict."""
        window, slots = self.window, self._slots
        if window is None or window.container_type != "ANVIL" or slots is None:
            raise RuntimeError("open an observed anvil first")
        if type(destination_slot) is not int or not 0 <= destination_slot < 36:
            raise ValueError("destination must be a player inventory slot")
        _validate_anvil_name(new_name)
        if material_count is not None and (type(material_count) is not int or not 1 <= material_count <= 255):
            raise ValueError("material_count must be an integer between 1 and 255")
        player_slot = self.inventory.slots.get(destination_slot)
        if player_slot is None:
            raise RuntimeError("anvil destination slot is unobserved")
        if int(player_slot.id):
            raise ValueError("the anvil result requires an empty inventory slot")
        inputs = {i: slots.get(i) for i in _ANVIL_SLOTS}
        primary, material = inputs[1], inputs[2]
        if (primary is None or not primary.id or not primary.net_id_variant or not primary.stack_size):
            raise ValueError("stage an observed item in the anvil input")
        if material is not None and material.id:
            if not material.net_id_variant or not material.stack_size:
                raise ValueError("the anvil material stack is unobserved")
            if material_count is not None and material_count > material.stack_size:
                raise ValueError("material_count exceeds the observed anvil material stack")
        elif material_count is not None:
            raise ValueError("material_count requires an observed anvil material")
        elif new_name is None:
            raise ValueError("provide a new name or stage an anvil material")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        request_id = self.inventory._allocate_request_id()

        def slot_info(name, index, net_id):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name], dynamic_id=None),
                slot=index, net_id_variant=int(net_id),
            )

        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[
                cereal.CraftRecipeOptionalActionData(recipe_net_id=0, filtered_string_index=0),
                *(cereal.ConsumeActionData(
                    amount=material_count if index == 2 and material_count is not None else int(item.stack_size),
                    source=slot_info(_ANVIL_SLOTS[index], index, item.net_id_variant),
                ) for index, item in inputs.items() if item is not None and item.id),
                cereal.TakeActionData(
                    amount=int(primary.stack_size), source=slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
                    destination=slot_info(_PLAYER_CONTAINERS[0], destination_slot, 0),
                ),
            ],
            strings_to_filter=[] if new_name is None else [new_name],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        origins = {}
        submitted_inputs = {}

        def before_write():
            check_game_mode()
            if self.window is not window or self._slots is None:
                raise RuntimeError("the anvil window changed before submission")
            if any(not _same_slot(item, self._slots.get(index)) for index, item in inputs.items()):
                raise RuntimeError("anvil inputs changed before submission")
            current = self.inventory.slots.get(destination_slot)
            if current is None:
                raise RuntimeError("anvil destination slot is unobserved")
            if not _same_slot(player_slot, current):
                raise RuntimeError("the result slot changed before submission")
            origins.update(self._anvil_origins)
            submitted_inputs.update(
                (index, self._slots[index]) for index, item in inputs.items() if item is not None and item.id
            )

        def apply(response):
            before = {} if self.window is window and self._slot_observers else None
            success = response.result.name == "SUCCESS"
            missing_inputs = set(submitted_inputs) if success else set()
            for container in response.containers or ():
                label = container.full_container_name.name.name
                for slot in container.slots:
                    index = int(slot.slot)
                    if _ANVIL_SLOTS.get(index) == label and self.window is window and self._slots is not None:
                        if self._anvil_origins.get(index) is not origins.get(index):
                            continue
                        current = self._slots.get(index)
                        if not slot.amount or (current is not None and current.id):
                            self._set_anvil_slot(index, _response_item(b, current, current, slot), before, corrected=True)
                            missing_inputs.discard(index)
                    elif label in _PLAYER_CONTAINERS and index == destination_slot:
                        current = self.inventory.slots.get(index)
                        if not _same_slot(player_slot, current):
                            continue
                        if success and slot.amount:
                            # Ordinary anvil operations preserve the item type.
                            # The verdict gives name and damage, but no item NBT.
                            output = b.SerializedNetworkItemStackDescriptor(
                                id=int(primary.id), stack_size=int(slot.amount), aux_value=int(primary.aux_value),
                                net_id_variant=None, block_runtime_id=int(primary.block_runtime_id),
                                user_data_buffer=b"",
                            )
                            self.inventory._set_slot(index, _response_item(b, output, output, slot))
                        elif not slot.amount:
                            self.inventory._set_slot(index, _response_item(b, current, current, slot))
            if self.window is window and self._slots is not None:
                for index in missing_inputs:
                    # A later descriptor is fresh even when its fields match the old stack.
                    if (self._anvil_origins.get(index) is origins.get(index)
                            and self._slots.get(index) is submitted_inputs[index]):
                        self._unconfirmed_transfer_slots.add(index)
            self._notify_slot_changes(window, before)

        return await self.inventory._request_item_stack(request, apply, timeout=timeout, _at_write=before_write)

    async def apply_smithing(self, recipes, recipe_id, destination_slot, *, timeout):
        window, layout, inventory = self.window, self._layout_token, self.inventory
        if not self._smithing_window_is_current(window, layout):
            raise RuntimeError("open a smithing table with three observed input slots on protocol 2225 first")
        if type(destination_slot) is not int or not 0 <= destination_slot < _MAIN_INVENTORY_SIZE:
            raise ValueError("destination must be a main inventory slot")
        recipe = recipes.get(recipe_id)
        if recipe is None:
            raise KeyError(f"the server sent no recipe {recipe_id!r}")
        if (recipe.kind != "smithing_transform_recipes" or recipe.tag != "smithing_table"
                or len(recipe.ingredients) != 3 or len(recipe.results) != 1
                or any(ingredient.count != 1 for ingredient in recipe.ingredients)):
            raise ValueError("smithing requires a server-announced vanilla netherite upgrade recipe")

        input_order = (2, 0, 1)  # Catalog order is template, base, then material.
        inputs = {index: self._known_container_cursor_slot(index) for index in input_order}
        if any(item is None or not item.id for item in inputs.values()):
            raise ValueError("stage confirmed template, base and material stacks before smithing")
        if not all(recipes._matches_ingredient(ingredient, item)
                   for ingredient, item in zip(recipe.ingredients, inputs.values(), strict=True)):
            raise ValueError("staged smithing inputs do not match the recipe")
        base = inputs[0]
        result, = recipe.results
        base_name = recipes.item_names.get(int(base.id), "")
        base_kind = base_name.removeprefix("minecraft:diamond_")
        material_names = tuple(recipes.item_names.get(int(inputs[index].id)) for index in (2, 1))
        if (material_names != ("minecraft:netherite_upgrade_smithing_template", "minecraft:netherite_ingot")
                or base_kind == base_name or result.name != f"minecraft:netherite_{base_kind}"
                or not result.item_id or result.count != 1 or result.aux_value or result.block_runtime_id
                or result.user_data_buffer != bytes(10)):
            raise ValueError("smithing requires a server-announced vanilla netherite upgrade recipe")
        destination = inventory.slots.get(destination_slot)
        if not _valid_transfer_stack(destination) or destination.id:
            raise ValueError("the smithing result requires an observed empty main inventory slot")
        output_data = bytes(base.user_data_buffer)
        base_metadata = read_item_user_data(output_data)

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        request_id = inventory._allocate_request_id()

        def slot_info(name, slot, net_id):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
                slot=slot, net_id_variant=net_id,
            )

        output = b.SerializedNetworkItemStackDescriptor(
            id=result.item_id, stack_size=1, aux_value=0, net_id_variant=None,
            block_runtime_id=0, user_data_buffer=output_data,
        )
        preview = cereal.NetworkItemInstanceDescriptorData(
            item_descriptor=cereal.ItemNameDescriptorData(full_name=result.name, aux_value=0),
            stack_size=1, block_runtime_id=0, user_data_buffer=output_data,
        )
        actions = [cereal.CraftRecipeActionData(recipe_net_id=recipe.net_id, num_crafts=1),
                   cereal.CraftResultsActionData(craft_results=[preview], num_crafts=1)]
        actions.extend(cereal.ConsumeActionData(
            amount=1, source=slot_info(*_SMITHING_SLOTS[index], int(item.net_id_variant)),
        ) for index, item in inputs.items())
        actions.append(cereal.TakeActionData(
            amount=1, source=slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
            destination=slot_info(_PLAYER_CONTAINERS[0], destination_slot, 0),
        ))
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id), actions=actions,
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        main_endpoint = (None, destination_slot)
        input_endpoints = {index: self._block_transfer_endpoint(index) for index in inputs}
        endpoints = frozenset((main_endpoint, *input_endpoints.values()))
        mode_generation = inventory._game_mode_generation()

        def at_write():
            if (not self._smithing_window_is_current(window, layout)
                    or inventory._game_mode_generation() is not mode_generation
                    or recipes.get(recipe_id) != recipe):
                raise RuntimeError("the smithing window, recipe or game mode changed before submission")
            if any(not _same_slot(item, self._known_container_cursor_slot(index)) for index, item in inputs.items()):
                raise RuntimeError("smithing inputs changed before submission")
            if (not inventory._can_plan_main_slot_write(destination_slot)
                    or destination_slot in inventory._count_observation_gaps
                    or not _same_slot(destination, inventory.slots.get(destination_slot))):
                raise RuntimeError("the smithing result slot changed before submission")
            if inventory._has_submitted_request(endpoints, except_request=inventory._pending_requests[request_id]):
                raise RuntimeError("a smithing slot has an item-stack request in flight")

        def mark_uncertain():
            # Fresh descriptors take precedence over the possibly submitted request.
            if self._smithing_window_is_current(window, layout):
                self._unconfirmed_transfer_slots.update(
                    index for index, item in inputs.items() if _same_slot(item, self._slots.get(index))
                )
            if _same_slot(destination, inventory.slots.get(destination_slot)):
                inventory._unconfirmed_swap_slots.add(main_endpoint)

        def apply(response):
            if response.result.name != "SUCCESS":
                return
            before = {} if self._slot_observers else None
            if self._smithing_window_is_current(window, layout):
                for index, original in inputs.items():
                    current = self._slots.get(index)
                    if not _same_slot(original, current):
                        continue
                    name, slot = _SMITHING_SLOTS[index]
                    receipt = _exchange_receipt(response, (name,), slot)
                    if current is not original or receipt is None or receipt.amount != original.stack_size - 1:
                        self._unconfirmed_transfer_slots.add(index)
                        continue
                    self._write_window_correction(index, _response_item(b, original, original, receipt), before)
                    self._unconfirmed_transfer_slots.discard(index)
            current = inventory.slots.get(destination_slot)
            if _same_slot(destination, current):
                receipt = _exchange_receipt(response, _PLAYER_CONTAINERS, destination_slot)
                if (current is destination and receipt is not None and receipt.amount == 1
                        and receipt.durability_correction == base_metadata.get("Damage", 0)
                        and (not receipt.custom_name.unredacted_string
                             or receipt.custom_name.unredacted_string == _custom_name(base_metadata))):
                    inventory._set_slot(destination_slot, _response_item(b, destination, output, receipt))
                    inventory._unconfirmed_swap_slots.discard(main_endpoint)
                else:
                    inventory._unconfirmed_swap_slots.add(main_endpoint)
            self._notify_slot_changes(window, before)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _at_write=at_write, _endpoints=endpoints, _exclusive_exchange=True,
            _on_unconfirmed=mark_uncertain, _on_failed_submission=mark_uncertain,
        )

    async def _transfer_virtual(self, window, chest_slot, player_slot, amount, *, into_container, timeout):
        if (type(chest_slot) is not int or not 0 <= chest_slot < self._window_slot_count
                or type(player_slot) is not int or not 0 <= player_slot < _MAIN_INVENTORY_SIZE
                or type(amount) is not int or not 1 <= amount <= 255):
            raise ValueError("virtual transfers require valid container and main inventory slots and an amount in 1..255")
        inventory = self.inventory
        b = self.packets.protocol.binding
        player_endpoint, chest_endpoint = (None, player_slot), (window, chest_slot)
        endpoints = frozenset((player_endpoint, chest_endpoint))
        player = inventory.slots.get(player_slot)
        chest = self._slots.get(chest_slot)
        source, destination = (player, chest) if into_container else (chest, player)

        def require_current(*, own=None):
            if self.window is not window or self._window_close_requested:
                raise RuntimeError("the virtual container closed or is closing")
            if (not _valid_transfer_stack(chest) or not _valid_transfer_stack(player)
                    or chest_slot in self._unconfirmed_transfer_slots
                    or inventory._main_transfer_slot_is_unconfirmed(player_slot)
                    or inventory._has_submitted_request(endpoints, except_request=own)
                    or not _same_slot(self._slots.get(chest_slot), chest)
                    or not _same_slot(inventory.slots.get(player_slot), player)):
                raise RuntimeError("virtual transfer slots need current server observations and no overlapping request")

        require_current()
        if not source.id:
            raise ValueError("the virtual transfer source slot is empty")
        cereal = b.ItemStackRequestCereal

        def address(name, index, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name], dynamic_id=None),
                slot=index, net_id_variant=int(item.net_id_variant or 0),
            )

        player_name, chest_name = _PLAYER_CONTAINERS[0], "VIRTUAL_CONTAINER"
        virtual_address, player_address = address(chest_name, chest_slot, chest), address(player_name, player_slot, player)
        if into_container:
            action = cereal.PlaceActionData(amount=amount, source=player_address, destination=virtual_address)
        else:
            action = cereal.TakeActionData(amount=amount, source=virtual_address, destination=player_address)
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action], strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observed = set()
        changes = {}
        originals = {chest_endpoint: chest, player_endpoint: player}
        conflicted = False

        def mark_uncertain(*, verdict=False):
            nonlocal conflicted
            conflicted = True
            if self.window is window and (verdict or chest_endpoint not in observed):
                self._unconfirmed_transfer_slots.add(chest_slot)
            if verdict or player_endpoint not in observed:
                inventory._unconfirmed_transfer_slots.add(player_slot)

        def observe(endpoint, item):
            nonlocal conflicted
            if not _valid_transfer_stack(item):
                conflicted = True
                return
            observed.add(endpoint)
            # A repeated original descriptor is not proof of the move. Two
            # distinct changes (including A -> B -> A) cannot be one echo.
            if endpoint in changes and not _same_slot(changes[endpoint], item):
                conflicted = True
            if not _same_slot(originals[endpoint], item):
                changes[endpoint] = item

        def apply(response):
            if response.result.name != "SUCCESS":
                return
            chest_receipt = _exchange_receipt(response, (chest_name,), chest_slot)
            player_receipt = _exchange_receipt(response, _PLAYER_CONTAINERS, player_slot)
            receipts = (player_receipt, chest_receipt) if into_container else (chest_receipt, player_receipt)
            if _confirmed_move_amount(source, destination, *receipts, amount) is None or conflicted:
                mark_uncertain(verdict=True)
                return
            chest_after = _response_item(b, chest, source, chest_receipt)
            player_after = _response_item(b, player, source, player_receipt)
            # Keep observed stacks, but do not release conflicting endpoints
            # as settled merely because the matching server verdict is SUCCESS.
            if ((self.window is window and chest_endpoint in observed
                    and not _same_slot(self._slots.get(chest_slot), chest_after))
                    or (player_endpoint in observed
                        and not _same_slot(inventory.slots.get(player_slot), player_after))):
                mark_uncertain(verdict=True)
                return
            before = {} if self.window is window and self._slot_observers else None
            if self.window is window and chest_endpoint not in observed:
                self._write_window_correction(chest_slot, chest_after, before)
            if player_endpoint not in observed:
                inventory._set_slot(player_slot, player_after)
            self._notify_slot_changes(window, before)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _endpoints=endpoints,
            _at_write=lambda: require_current(own=inventory._pending_requests[request_id]),
            _on_unconfirmed=mark_uncertain, _on_slot_observed=observe,
            _exclusive_exchange=True, _on_failed_submission=mark_uncertain,
        )

    async def _transfer(
        self, source_slot: int, destination_slot: int, amount: int,
        *, into_container: bool, timeout: float, _queued: bool = False,
        block_container: str | None = None,
        _expected_slots: tuple[object, object] | None = None,
        _expected_slot_count: int | None = None,
        _on_unconfirmed: Callable[[], None] | None = None,
        _range_window_current: Callable[[], bool] | None = None,
        _before_range_write: Callable[[int], None] | None = None,
        _on_range_confirmed: Callable[[int, object], None] | None = None,
        _require_stack_identity: bool = False,
    ):
        window = self.window
        if window is not None and window.session_id is not None:
            if _queued or block_container is not None or _expected_slots is not None:
                raise RuntimeError("use direct take/put for virtual container transfers")
            chest_slot, player_slot = (destination_slot, source_slot) if into_container else (source_slot, destination_slot)
            return await self._transfer_virtual(window, chest_slot, player_slot, amount,
                                                into_container=into_container, timeout=timeout)
        equipment = window is not None and window.container_type == "HORSE"
        entity_container = self._entity_container
        kind = entity_container.actor_type if equipment and entity_container is not None else None
        pack_animal = kind in _PACK_ANIMALS
        llama = kind == _LLAMA
        exact_animal = pack_animal or llama
        if equipment and (
            entity_container is None or entity_container.actor_type not in _EQUIPMENT_ANIMALS
            or window.entity_unique_id != entity_container.entity_id or self.packets.protocol.number != 2225
            or block_container is not None
            or (not exact_animal and (_expected_slots is not None or _range_window_current is not None))
        ):
            raise RuntimeError("this horse equipment window is read-only")
        horse = kind == _HORSE
        animal = kind.removeprefix("minecraft:") if equipment else None
        if window is None or self._slots is None:
            raise RuntimeError("container window or its server-reported slots are unavailable")
        storage_name = self._window_open_block_name
        fixed_storage = storage_name in _FIXED_STORAGE_BLOCKS and self._tracks_storage_block(window, storage_name)

        def check_storage_write():
            closing = self._window_close_requested
            if (not closing and storage_name != _BARREL) or not self._fixed_storage_write_expired(window):
                return
            if _expected_slots is not None:
                raise _InventoryMoveNotSubmitted("window_changed")
            if closing:
                raise RuntimeError("the storage window is closing")
            raise RuntimeError("container transfer endpoint changed before submission")

        check_storage_write()
        layout = self._layout_token
        observed_slot_count = self._observed_window_slot_count(window)
        smithing = window.container_type == "SMITHING_TABLE"
        if smithing and not self._smithing_window_is_current(window, layout):
            raise RuntimeError("open a smithing table with three observed input slots on protocol 2225 first")
        opening_pair = self._observed_paired_chest_halves(window)
        tracked_ender = self._tracks_ender_chest(window)
        shulker_name = self._tracked_shulker_name(window)
        shulker_range = block_container == _SHULKER_CONTAINER and _on_range_confirmed is not None
        if (self._ordinary_chest_replaced()
                or (opening_pair is not None and not self._paired_chest_window_is_current(window))
                or (tracked_ender and not self._ender_window_is_current(window))
                or (shulker_name is not None and self._storage_block_replaced)):
            if _range_window_current is not None:
                raise _InventoryMoveNotSubmitted("window_changed")
            if _expected_slots is not None:
                return None
            if shulker_name is not None and self._storage_block_replaced:
                raise RuntimeError("the target block no longer matches the active window")
            raise RuntimeError("container transfer endpoint changed before submission")
        if _expected_slot_count is not None and observed_slot_count != _expected_slot_count:
            raise RuntimeError("container slot count changed before transfer")
        strict_slot_count = None
        if entity_container is not None:
            entity_container.require_visible()
            if entity_container.actor_type == _CHEST_BOAT or window.container_type == "HOPPER":
                strict_slot_count = entity_container.slot_count(window)
                if strict_slot_count is None:
                    raise RuntimeError("the entity window has an unsupported container type")
        elif window.container_type in ("CONTAINER", "HOPPER") and window.entity_unique_id not in (-1, 0):
            raise RuntimeError("cannot transfer through an unbound entity container")
        if not 0 <= source_slot <= 255 or not 0 <= destination_slot <= 255:
            raise ValueError("item-stack request slots must fit in a byte")
        if not 1 <= amount <= 255:
            raise ValueError("item-stack request amount must be between 1 and 255")
        chest_slot, player_slot = (destination_slot, source_slot) if into_container else (source_slot, destination_slot)
        if smithing and (type(player_slot) is not int or not 0 <= player_slot < _MAIN_INVENTORY_SIZE):
            raise ValueError("smithing transfers require a main inventory slot")
        pack_saddle = pack_animal and type(chest_slot) is int and chest_slot == 0
        llama_decor = llama and type(chest_slot) is int and chest_slot == 0
        cargo = exact_animal and not (pack_saddle or llama_decor)
        llama_layout = self._current_llama_equipment_layout(entity_container) if llama else None

        if horse:
            if (type(chest_slot) is not int or chest_slot not in _HORSE_SLOT_ITEMS
                    or type(amount) is not int or amount != 1 or type(player_slot) is not int
                    or not 0 <= player_slot < _MAIN_INVENTORY_SIZE):
                raise ValueError("horse transfers require one item between equipment slot 0 or 1 and a main inventory slot")
            strict_slot_count = _HORSE_SLOT_COUNT
        elif pack_saddle:
            if _expected_slots is not None or _range_window_current is not None:
                raise ValueError(f"{animal} saddle transfers require a single-item call")
            if (type(amount) is not int or amount != 1 or type(player_slot) is not int
                    or not 0 <= player_slot < _MAIN_INVENTORY_SIZE):
                raise ValueError(f"{animal} saddle transfers require one item between equipment slot 0 and main inventory")
            if not self._pack_animal_saddle or observed_slot_count not in _PACK_ANIMAL_EQUIPMENT_SIZES:
                raise RuntimeError(f"the active {animal} window does not confirm a complete saddle layout")
            strict_slot_count = observed_slot_count
        elif llama_decor:
            if _expected_slots is not None or _range_window_current is not None:
                raise ValueError("llama decor transfers require a single-item call")
            if (type(amount) is not int or amount != 1
                    or type(player_slot) is not int or not 0 <= player_slot < _MAIN_INVENTORY_SIZE):
                raise ValueError("llama transfers require one carpet between equipment slot 0 and main inventory")
            if llama_layout is None:
                raise RuntimeError("the active llama window does not confirm its decor layout")
            strict_slot_count = llama_layout.slot_count()
        elif cargo:
            strict_slot_count = (self._animal_cargo_slot_count(window, entity_container) if llama
                                 else _PACK_ANIMAL_SLOT_COUNT)
            if strict_slot_count is None:
                raise RuntimeError("the active llama window does not confirm a chested cargo layout")
            if (type(chest_slot) is not int or not 1 <= chest_slot < strict_slot_count
                    or type(amount) is not int or type(player_slot) is not int
                    or not 0 <= player_slot < _MAIN_INVENTORY_SIZE):
                raise ValueError(f"{animal} transfers require a cargo slot within 1..{strict_slot_count - 1} "
                                 "and a main inventory slot")
        if strict_slot_count is not None:
            if not 0 <= chest_slot < strict_slot_count:
                raise ValueError(f"the entity container slot must be in range({strict_slot_count})")
            if observed_slot_count != strict_slot_count:
                raise RuntimeError("the active entity container has an unsupported slot count")
        if block_container is not None and (
            (block_container not in ("LEVEL_ENTITY_CONTAINER", "BARREL_CONTAINER") and not (
                shulker_range and shulker_name is not None and self._storage_window_is_current(window, shulker_name)
            ))
            or window.container_type != "CONTAINER" or window.position is None
        ):
            raise RuntimeError("no matching observed block container window")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        player_name = _PLAYER_CONTAINERS[0]
        exact_block = (block_container is None and _expected_slots is None and self._blocks is not None
                       and window.container_type == "CONTAINER" and window.entity_unique_id == -1
                       and window.position is not None and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"))
        target_name = None
        shulker = False
        if exact_block:
            # The open packet uses the same type as an ordinary chest. Bound
            # the distinct item-stack address to the observed block and its window layout.
            name = self._observed_window_block_name(window)
            target_name = self._current_window_block_name(window)
            shulker = name in _SHULKER_BOXES or target_name in _SHULKER_BOXES
            if shulker:
                if name != target_name:
                    raise RuntimeError("the shulker box no longer matches the active window")
                if not 0 <= chest_slot < 27:
                    raise ValueError("the shulker box slot must be in range(27)")
                if observed_slot_count != 27:
                    raise RuntimeError("the active shulker box has an unsupported slot count")

        if horse or pack_saddle or llama_decor:
            container_name = _HORSE_EQUIP_CONTAINER
        elif cargo:
            container_name = "LEVEL_ENTITY_CONTAINER"
        elif shulker or shulker_range:
            container_name = _SHULKER_CONTAINER
            strict_slot_count = 27
        else:
            container_name = block_container or self._container_slot_name(window, chest_slot)
        wire_slot = _SMITHING_SLOTS[chest_slot][1] if smithing else chest_slot
        target_replaced = False
        stop_watching = None

        def observe_target(name: str | None):
            nonlocal target_name, target_replaced
            if name is None:
                return
            if target_name is None:
                # A first observation can establish a legacy window's target.
                # A different address or air invalidates the prepared request.
                target_name = name
                target_replaced = (name == "minecraft:air" or name in _SHULKER_BOXES
                                   or (name == "minecraft:barrel" and container_name != "BARREL_CONTAINER"))
            elif name != target_name:
                target_replaced = True

        slot_names = _WINDOW_SLOT_NAMES.get(window.container_type)
        brewing = window.container_type == "BREWING_STAND"
        player_endpoint = (None, player_slot)
        block_endpoint = self._block_transfer_endpoint(chest_slot, domain=container_name)
        paired_halves = opening_pair
        if paired_halves is None and observed_slot_count == 54 and self._window_open_block_name == "minecraft:chest":
            paired_halves = self._verified_chest_halves(window.position, self._chest_facing(window.position))
        shared_anchor = block_endpoint if (paired_halves is not None or (
            observed_slot_count == 27 and _storage_window_domain(self._window_open_block_name) == container_name
        )) else None
        chest_endpoint = block_endpoint if entity_container is None else (entity_container.instance, chest_slot)
        endpoints = {player_endpoint}
        if chest_endpoint is not None:
            # Use the physical slot across re-opens, independent of window ID.
            endpoints.add(chest_endpoint)
        endpoints = frozenset(endpoints)
        pending = self.inventory._requests_for_endpoints(endpoints)

        def has_pending_ender_overlap(requests, *, own=None):
            return block_endpoint is not None and block_endpoint.ender_session is not None and any(
                request is not own and any(
                    isinstance(endpoint, _BlockTransferEndpoint)
                    and block_endpoint.same_ender_slot(endpoint, allow_possible=True)
                    for endpoint in request.endpoints
                )
                for request in requests
            )

        def slots_unconfirmed():
            return (self.inventory._main_transfer_slot_is_unconfirmed(player_slot)
                    or self._transfer_slot_is_unconfirmed(chest_slot, block_endpoint))

        if _expected_slots is not None and (pending or slots_unconfirmed()):
            return None
        if equipment and (pending or slots_unconfirmed()):
            raise RuntimeError(f"{animal} transfer slots need a fresh server observation and no pending item request")
        if smithing and (slots_unconfirmed() or self.inventory._has_submitted_request(endpoints)):
            raise RuntimeError("smithing transfer slots need a fresh server observation and no pending item request")
        if has_pending_ender_overlap(pending):
            raise RuntimeError("ender chest slot has an unsettled item-stack request")
        blockers = tuple(request.reply for request in pending if request.range_step)

        if into_container:
            source_name, destination_name = player_name, container_name
            action_type = cereal.PlaceActionData
        else:
            source_name, destination_name = container_name, player_name
            action_type = cereal.TakeActionData

        def slot_info(name, slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ),
                slot=slot,
                net_id_variant=int(item.net_id_variant or 0),
            )

        request_id = self.inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        source = original_chest = original_player = original_equipment_item_name = None

        def equipment_layout_is_known():
            return (self._equipment_layout_is_known(strict_slot_count)
                    and (not exact_animal or not self._window_close_requested)
                    and (not cargo or self._animal_cargo_slot_count(window, entity_container) == strict_slot_count)
                    and (not llama_decor or self._current_llama_equipment_layout(entity_container) is llama_layout))

        def equipment_source_name(item):
            if item is not None and int(item.id) != 0 and int(item.stack_size) == 1 and item.net_id_variant:
                name = self._item_names.get(int(item.id))
                allowed = _LLAMA_CARPETS if llama else _HORSE_SLOT_ITEMS[chest_slot]
                if name in allowed and (not exact_animal or _valid_transfer_stack(item)):
                    return name

        def prepare_request():
            nonlocal source, original_chest, original_player, original_equipment_item_name
            original_chest = self._slots.get(chest_slot)
            original_player = self.inventory.slots.get(player_slot)
            if into_container:
                source = self.inventory.item_or_empty(source_slot)
                destination = original_chest or self.inventory.item_or_empty(-1)
            else:
                source = original_chest
                destination = self.inventory.item_or_empty(destination_slot)
            if smithing and not all(map(_valid_transfer_stack, (original_chest, original_player))):
                raise RuntimeError("smithing transfer requires observed input and inventory slots")
            if _expected_slots is not None and (
                not _same_slot(source, _expected_slots[0]) or not _same_slot(destination, _expected_slots[1])
            ):
                raise RuntimeError("container transfer slots changed before submission")
            if equipment:
                observed_destination = original_chest if into_container else original_player
                if not equipment_layout_is_known() or not self._equipment_player_slot_is_known(player_slot, original_player):
                    raise RuntimeError(f"{animal} transfer requires observed {animal} equipment and main inventory slots")
                if cargo:
                    if not _valid_transfer_stack(source) or not source.id or amount > source.stack_size:
                        raise ValueError(f"{animal} transfers require no more than the observed source stack")
                    if not _valid_transfer_stack(observed_destination):
                        raise RuntimeError(f"{animal} transfer destination needs a valid server stack observation")
                    if observed_destination.id and observed_destination.id != source.id:
                        raise ValueError(f"{animal} transfer destination must be empty or contain the same item type")
                    if observed_destination.net_id_variant == source.net_id_variant:
                        raise RuntimeError(f"{animal} transfer requires distinct stack network IDs")
                else:
                    original_equipment_item_name = equipment_source_name(source)
                    if original_equipment_item_name is None:
                        if llama:
                            item_kind = "ordinary carpet"
                        else:
                            item_kind = "saddle" if chest_slot == 0 else "piece of horse armor"
                        raise ValueError(f"{animal} transfer source must be one server-registered {item_kind}")
                    if observed_destination is None or (observed_destination.id or observed_destination.stack_size
                                                        or observed_destination.net_id_variant):
                        raise ValueError(f"{animal} transfer destination must be an observed empty slot")
            if source is None or int(source.id) == 0:
                raise ValueError("source slot has no observed item")
            request.actions = [action_type(
                amount=amount,
                source=slot_info(source_name, source_slot if into_container else wire_slot, source),
                destination=slot_info(destination_name, wire_slot if into_container else destination_slot, destination),
            )]

        if not blockers:
            prepare_request()

        anvil_origins = {}
        anvil_observation = None
        observed_quantities: dict[_TransferEndpoint, int] = {}
        observed_changes: dict[_TransferEndpoint, object] = {}
        observed_player = None
        original_shulker_observation = None
        fresh_shulker = False
        shulker_conflicted = False
        exclusive_range = shulker_range or (tracked_ender and _range_window_current is not None)
        protect_range_observations = exclusive_range or (_range_window_current is not None and entity_container is not None)
        brewing_slot_changed = False
        equipment_overlap = False

        def mark_equipment_overlap():
            nonlocal equipment_overlap
            if exact_animal:
                pending = self.inventory._pending_requests.get(request_id)
                # The write hook revalidates unsent slots. A failed send can
                # remove an already submitted request before notifying us.
                if pending is not None and not pending.submitted:
                    return
                mark_equipment_slots_unconfirmed()
            equipment_overlap = True

        def mark_shulker_overlap():
            nonlocal shulker_conflicted
            pending = self.inventory._pending_requests.get(request_id)
            # The write hook revalidates queued slots. A send failure can remove a submitted request first.
            if pending is None or pending.submitted:
                shulker_conflicted = True
                _on_unconfirmed()

        on_range_overlap = mark_shulker_overlap if shulker_range else _on_unconfirmed

        def observe_pending_slot(endpoint, current):
            nonlocal brewing_slot_changed, observed_player, original_shulker_observation, fresh_shulker
            if exclusive_range and endpoint == player_endpoint:
                # A server description can repeat the pre-request value.
                observed_player = current if _valid_transfer_stack(current) else None
            elif shulker_range and endpoint == chest_endpoint:
                # A reopened box can establish freshness without describing the old window.
                fresh_shulker = _valid_transfer_stack(current)
                if window_is_current():
                    original_shulker_observation = current
            original = original_player if endpoint == player_endpoint else original_chest
            if equipment:
                if endpoint in observed_changes:
                    if not _same_slot(observed_changes[endpoint], current):
                        mark_equipment_overlap()
                elif not _same_slot(original, current):
                    observed_changes[endpoint] = current
                return
            if protect_range_observations:
                if endpoint != player_endpoint and not window_is_current():
                    return
                # A single observation can be an echo. Two different changes
                # to the endpoint, including A -> B -> A, cannot be one echo.
                if endpoint in observed_changes:
                    if not _same_slot(observed_changes[endpoint], current):
                        on_range_overlap()
                        observed_changes[endpoint] = current
                elif not _same_slot(original, current):
                    observed_changes[endpoint] = current
                return
            if brewing and endpoint == chest_endpoint and not _same_slot(original_chest, current):
                # Keep the evidence even if another full observation restores the old value.
                brewing_slot_changed = True
            if _on_unconfirmed is None or not _same_stack(original, current) or _same_slot(original, current):
                return
            amount = int(current.stack_size)
            # Two different changes cannot both be echoes of one receipt.
            if observed_quantities.setdefault(endpoint, amount) != amount:
                _on_unconfirmed()

        def check_receipt_echo(endpoint, original, slot):
            observed = observed_quantities.get(endpoint)
            if _on_unconfirmed is None or observed is None:
                return
            net_id = slot.item_stack_net_id
            if observed != int(slot.amount) or (
                net_id is not None and int(net_id.raw_id) != int(original.net_id_variant or 0)
            ):
                _on_unconfirmed()

        def before_anvil_transfer():
            nonlocal anvil_observation
            if self.window is not window or self._slots is None:
                raise RuntimeError("the anvil window changed before submission")
            if (not _same_slot(original_chest, self._slots.get(chest_slot))
                    or not _same_slot(original_player, self.inventory.slots.get(player_slot))):
                raise RuntimeError("anvil transfer slots changed before submission")
            anvil_origins.update(self._anvil_origins)
            anvil_observation = self._slots.get(chest_slot)

        def window_is_current():
            return (self.window is window and self._layout_token is layout
                    and (not smithing or self._smithing_window_is_current(window, layout))
                    and not self._ordinary_chest_replaced()
                    and (opening_pair is None or self._paired_chest_window_is_current(window))
                    and (not tracked_ender or self._ender_window_is_current(window))
                    and (shulker_name is None or self._storage_window_is_current(window, shulker_name))
                    and (entity_container is None or
                         (self._entity_container is entity_container and entity_container.is_visible())))

        def mark_smithing_uncertain():
            if window_is_current() and _same_slot(original_chest, self._slots.get(chest_slot)):
                self._unconfirmed_transfer_slots.add(chest_slot)
            if _same_slot(original_player, self.inventory.slots.get(player_slot)):
                self.inventory._unconfirmed_swap_slots.add(player_endpoint)

        def valid_move_receipts(response):
            if not (smithing or _require_stack_identity) or response.result.name != "SUCCESS":
                return True
            chest = _exchange_receipt(response, (container_name,), wire_slot)
            player = _exchange_receipt(response, _PLAYER_CONTAINERS, player_slot)
            destination = original_chest if into_container else original_player
            from_slot, to_slot = (player, chest) if into_container else (chest, player)
            if _confirmed_move_amount(source, destination, from_slot, to_slot, amount) is not None:
                return True
            if smithing:
                mark_smithing_uncertain()
                return False
            if _on_unconfirmed is not None:
                _on_unconfirmed()
            if window_is_current() and _same_slot(self._slots.get(chest_slot), original_chest):
                self._mark_transfer_slot_unconfirmed(chest_slot, block_endpoint, window_current=True)
            if _same_slot(self.inventory.slots.get(player_slot), original_player):
                self.inventory._unconfirmed_transfer_slots.add(player_slot)
            return False

        def mark_equipment_slots_unconfirmed():
            current = window_is_current() and equipment_layout_is_known()
            if current:
                self._unconfirmed_transfer_slots.add(chest_slot)
            # A late verdict cannot replace a newer player observation.
            if current or self.inventory.slots.get(player_slot) is original_player:
                self.inventory._unconfirmed_transfer_slots.add(player_slot)

        def apply_equipment(response):
            if response.result.name != "SUCCESS":
                return

            player_slots = self.inventory.slots
            current_player = player_slots.get(player_slot)
            if not window_is_current() or not equipment_layout_is_known():
                # A submitted success can change the player slot even when the
                # response omits that correction. Preserve any newer observation.
                mark_equipment_slots_unconfirmed()
                return

            known = (self._slots[chest_slot], current_player)
            originals = (original_chest, original_player)
            if exact_animal:
                receipts = (_exchange_receipt(response, (container_name,), chest_slot),
                            _exchange_receipt(response, (player_name,), player_slot))
                moved = _confirmed_entity_move(
                    source, original_chest if into_container else original_player,
                    receipts[::-1] if into_container else receipts, amount,
                    ((self._slots, (chest_slot,)), (player_slots, (player_slot,))),
                )
                confirmed = moved is not None and (
                    cargo or equipment_source_name(source) == original_equipment_item_name
                )
            else:
                def horse_receipt(name, index):
                    slots = [slot for container in response.containers or ()
                             if container.full_container_name.dynamic_id is None
                             and container.full_container_name.name.name == name
                             for slot in container.slots if int(slot.slot) == index]
                    return slots[0] if len(slots) == 1 else None

                def receipt_matches(receipt, index, count):
                    if receipt is None or int(receipt.requested_slot) != index or int(receipt.amount) != count:
                        return False
                    net_id = receipt.item_stack_net_id
                    return not count or (net_id is not None and int(net_id.raw_id) != 0)

                receipts = (horse_receipt(container_name, chest_slot), horse_receipt(player_name, player_slot))
                confirmed = (equipment_source_name(source) == original_equipment_item_name
                             and receipt_matches(receipts[0], chest_slot, amount if into_container else 0)
                             and receipt_matches(receipts[1], player_slot, 0 if into_container else amount))

            if confirmed and not equipment_overlap:
                corrected = tuple(
                    _response_item(b, original, source, receipt)
                    for original, receipt in zip(originals, receipts, strict=True)
                )
                # BDS can send an authoritative slot echo before the response.
                # Keep newer observations and apply only the two matched corrections.
                endpoints_match = all(
                    _same_slot(current, after) or (endpoint not in observed_changes and _same_slot(current, original))
                    for endpoint, current, after, original in zip(
                        (chest_endpoint, player_endpoint), known, corrected, originals, strict=True
                    )
                )
                if endpoints_match and self._equipment_player_slot_is_known(player_slot, known[1], correction=corrected[1]):
                    before = {} if self._slot_observers else None
                    if not _same_slot(known[0], corrected[0]):
                        self._record_slot_before(chest_slot, before)
                        self._slots[chest_slot] = corrected[0]
                        self._slots_updated.set()
                    if not _same_slot(known[1], corrected[1]):
                        self.inventory._set_slot(player_slot, corrected[1])
                    if cargo and _on_range_confirmed is not None:
                        _on_range_confirmed(moved, receipts[0] if into_container else receipts[1])
                    self._notify_slot_changes(window, before)
                    return
            mark_equipment_slots_unconfirmed()

        def apply_shulker(response):
            if response.result.name != "SUCCESS" or not valid_move_receipts(response):
                return
            own = self.inventory._pending_requests[request_id]
            for group in response.containers or ():
                if group.full_container_name.name.name != container_name or group.full_container_name.dynamic_id is not None:
                    continue
                for slot in group.slots:
                    index = int(slot.slot)
                    if index != chest_slot and slot.requested_slot == index and 0 <= index < observed_slot_count:
                        self._mark_late_container_overlap(block_endpoint, index, halves=None, except_request=own)

            # The request owns only its two endpoints. Extra player corrections
            # can report overlap through Inventory without rewriting other slots.
            chest_reply = _exchange_receipt(response, (container_name,), chest_slot)
            player_reply = _exchange_receipt(response, (player_name,), player_slot)
            current_window = window_is_current()
            chest_now = self._slots.get(chest_slot) if current_window else original_shulker_observation
            player_now = self.inventory.slots.get(player_slot)
            fresh_player = observed_player is not None and _same_slot(player_now, observed_player)
            if not shulker_conflicted and chest_reply is not None and player_reply is not None:
                chest_delta = int(chest_reply.amount) - int(original_chest.stack_size)
                player_delta = int(player_reply.amount) - int(original_player.stack_size)
                moved = chest_delta if into_container else player_delta
                if 0 < moved <= amount and chest_delta + player_delta == 0:
                    chest_after = _response_item(b, original_chest, source, chest_reply)
                    player_after = _response_item(b, original_player, source, player_reply)
                    chest_observed = original_shulker_observation is not None or (
                        current_window and not _same_slot(chest_now, original_chest)
                    )
                    player_observed = fresh_player or not _same_slot(player_now, original_player)
                    if ((not chest_observed or _same_slot(chest_now, chest_after))
                            and (not player_observed or _same_slot(player_now, player_after))):
                        before = {} if current_window and self._slot_observers else None
                        if current_window and not chest_observed:
                            self._write_window_correction(chest_slot, chest_after, before)
                        if not player_observed:
                            self.inventory._set_slot(player_slot, player_after)
                        _on_range_confirmed(moved, chest_reply if into_container else player_reply)
                        self._notify_slot_changes(window, before)
                        return
            if not fresh_shulker:
                self._mark_transfer_slot_unconfirmed(chest_slot, block_endpoint, window_current=current_window)
            if not fresh_player:
                self.inventory._unconfirmed_transfer_slots.add(player_slot)

        def apply(response):
            # A reply can correct other slots as well as the action's endpoints.
            # The response carries amounts/net IDs, not item types: unknown
            # nonempty slots stay unknown until an inventory packet identifies them.
            if not valid_move_receipts(response):
                return
            before = {} if self._slot_observers and window_is_current() else None
            empty = self.inventory.item_or_empty(-1)
            player_slots = self.inventory.slots
            fresh_player = observed_player is not None and _same_slot(observed_player, player_slots.get(player_slot))
            success = response.result.name == "SUCCESS"
            chest_receipts = player_receipts = 0

            def correct(current, original, is_endpoint, slot):
                stale_endpoint = is_endpoint and not _same_slot(original, current)
                if stale_endpoint and (not slot.amount or (brewing and not _same_stack(original, current))):
                    # The reply cannot identify a newer stack by amount alone.
                    return current
                if is_endpoint and not stale_endpoint and success:
                    return _response_item(b, current or empty, source, slot)
                # Outside those request endpoints, a nonempty correction must
                # identify the same observed stack to retain its type and metadata.
                corrected = None
                if not slot.amount or (current is not None and current.net_id_variant):
                    corrected = _correct_observed_item(b, current, slot)
                return current if stale_endpoint and corrected is None else corrected

            def preserve_observed_endpoint(endpoint, current, original, slot, *, fresh=False):
                if not protect_range_observations or (
                    not fresh and endpoint not in observed_changes and _same_slot(original, current)
                ):
                    return False
                expected = _response_item(b, original or empty, source, slot)
                if _on_unconfirmed is not None and not _same_slot(expected, current):
                    _on_unconfirmed()
                return True

            for container in response.containers or ():
                name = container.full_container_name.name.name
                for slot in container.slots:
                    index = int(slot.slot)
                    if smithing:
                        logical = _SMITHING_RECEIPT_SLOTS.get((name, index))
                        matches_window = (logical is not None and slot.requested_slot == index
                                          and container.full_container_name.dynamic_id is None)
                        if matches_window:
                            index = logical
                    elif slot_names is not None:
                        matches_window = 0 <= index < len(slot_names) and name == slot_names[index]
                    elif window.container_type == "ANVIL":
                        matches_window = _ANVIL_SLOTS.get(index) == name
                    else:
                        matches_window = name == container_name and (
                            strict_slot_count is None or 0 <= index < strict_slot_count
                        )
                    preserve_window_slot = preserve_player_slot = False
                    if matches_window and index == chest_slot:
                        chest_receipts += 1
                        check_receipt_echo(chest_endpoint, original_chest, slot)
                        if protect_range_observations:
                            observed = (self._slots.get(index) if self._slots is not None and window_is_current()
                                        else observed_changes.get(chest_endpoint, original_chest))
                            preserve_window_slot = preserve_observed_endpoint(chest_endpoint, observed, original_chest, slot)
                    if name in _PLAYER_CONTAINERS and index == player_slot:
                        player_receipts += 1
                        check_receipt_echo(player_endpoint, original_player, slot)
                        preserve_player_slot = preserve_observed_endpoint(
                            player_endpoint, player_slots.get(index), original_player, slot, fresh=fresh_player,
                        )
                    if matches_window and self._slots is not None and window_is_current():
                        if preserve_window_slot:
                            continue
                        current = self._slots.get(index)
                        if smithing and index == chest_slot and current is not original_chest:
                            if success and _same_slot(original_chest, current):
                                self._unconfirmed_transfer_slots.add(chest_slot)
                            continue
                        if brewing and index == chest_slot and (brewing_slot_changed or not _same_slot(original_chest, current)):
                            # Brewing can consume or replace a stack while the request is in flight.
                            continue
                        if window.container_type == "ANVIL":
                            if self._anvil_origins.get(index) is not anvil_origins.get(index):
                                continue
                            self._set_anvil_slot(index, correct(current, current, index == chest_slot, slot),
                                                 before, corrected=True)
                            continue
                        additional_to = self.inventory._pending_requests[request_id] if index != chest_slot else None
                        self._write_window_correction(
                            index, correct(current, original_chest, index == chest_slot, slot), before,
                            additional_to=additional_to,
                        )
                        if smithing:
                            self._unconfirmed_transfer_slots.discard(index)
                    elif (success and matches_window and shared_anchor is not None and index != chest_slot
                          and 0 <= index < observed_slot_count and slot.requested_slot == index
                          and container.full_container_name.dynamic_id is None):
                        self._mark_late_container_overlap(
                            shared_anchor, index, halves=paired_halves,
                            except_request=self.inventory._pending_requests[request_id],
                        )
                    elif name in _PLAYER_CONTAINERS:
                        if preserve_player_slot:
                            continue
                        current = player_slots.get(index)
                        if smithing and index == player_slot and current is not original_player:
                            if success and _same_slot(original_player, current):
                                self.inventory._unconfirmed_swap_slots.add(player_endpoint)
                            continue
                        updated = correct(current, original_player, index == player_slot, slot)
                        if updated is not current:
                            self.inventory._set_slot(index, updated)
                            if smithing and index == player_slot:
                                self.inventory._unconfirmed_swap_slots.discard(player_endpoint)
            if success:
                if chest_receipts != 1:
                    if window.container_type == "ANVIL":
                        # An omitted correction cannot invalidate a newer slot observation.
                        if (window_is_current() and self._slots is not None
                                and self._anvil_origins.get(chest_slot) is anvil_origins.get(chest_slot)
                                and self._slots.get(chest_slot) is anvil_observation):
                            self._unconfirmed_transfer_slots.add(chest_slot)
                    else:
                        self._mark_transfer_slot_unconfirmed(chest_slot, block_endpoint,
                                                             window_current=window_is_current())
                if player_receipts != 1 and not fresh_player:
                    self.inventory._unconfirmed_transfer_slots.add(player_slot)
            self._notify_slot_changes(window, before)

        def check_range_window():
            if (not _range_window_current()
                    or self._block_transfer_endpoint(chest_slot, domain=container_name) != block_endpoint):
                raise _InventoryMoveNotSubmitted("window_changed")

        def expected_endpoints():
            expected_chest, expected_player = _expected_slots[::-1] if into_container else _expected_slots
            chest = None if self._slots is None else self._slots.get(chest_slot)
            player = self.inventory.slots.get(player_slot)
            if slots_unconfirmed():
                reason = "container transfer slots need a fresh server observation"
            elif (not _same_slot(expected_chest, chest)
                    or not _same_slot(expected_player, player)
                    or not _same_slot(expected_player, self.inventory.item_or_empty(player_slot))):
                reason = "container transfer slots changed before submission"
            else:
                return chest, player
            if _before_range_write is not None:
                raise _InventoryMoveNotSubmitted("unobserved")
            raise RuntimeError(reason)

        def before_write():
            nonlocal original_chest, original_player
            check_storage_write()
            if smithing and (not window_is_current() or slots_unconfirmed()
                             or not _same_slot(original_chest, self._slots.get(chest_slot))
                             or not _same_slot(original_player, self.inventory.slots.get(player_slot))
                             or self.inventory._has_submitted_request(
                                 endpoints, except_request=self.inventory._pending_requests[request_id])):
                raise RuntimeError("smithing transfer slots changed before submission")
            if _range_window_current is None:
                try:
                    if entity_container is not None:
                        entity_container.require_visible()
                    if self.window is window and (self._ordinary_chest_replaced()
                                                  or (shulker_name is not None and self._storage_block_replaced)):
                        raise RuntimeError("the target block no longer matches the active window")
                    if not window_is_current():
                        raise RuntimeError("container transfer endpoint changed before submission")
                    if block_endpoint is not None and block_endpoint.ender_session is not None:
                        own = self.inventory._pending_requests[request_id]
                        if has_pending_ender_overlap(self.inventory._requests_for_endpoints((block_endpoint,)), own=own):
                            raise RuntimeError("ender chest slot has an unsettled item-stack request")
                    if equipment:
                        own_request = self.inventory._pending_requests[request_id]
                        current_player = self.inventory.slots.get(player_slot)
                        if (not equipment_layout_is_known() or slots_unconfirmed()
                                or (not cargo and equipment_source_name(source) != original_equipment_item_name)
                                or not _same_slot(original_chest, self._slots.get(chest_slot))
                                or not _same_slot(original_player, current_player)
                                or not self._equipment_player_slot_is_known(player_slot, current_player)
                                or any(request is not own_request for request in
                                       self.inventory._requests_for_endpoints(endpoints))):
                            raise RuntimeError(f"{animal} transfer slots changed before submission")
                        original_player = current_player
                    if exact_block:
                        name = self._current_window_block_name(window)
                        observe_target(name)
                        if target_replaced or (shulker and name != target_name):
                            raise RuntimeError("the target block no longer matches the active window")
                finally:
                    if stop_watching is not None:
                        stop_watching()
                return
            check_range_window()
            if (exclusive_range or cargo) and self.inventory._has_submitted_request(
                endpoints, except_request=self.inventory._pending_requests[request_id],
            ):
                raise _InventoryMoveNotSubmitted("unconfirmed")
            if _before_range_write is not None:
                _before_range_write(request_id)
            original_chest, original_player = expected_endpoints()
            if cargo and not self._equipment_player_slot_is_known(player_slot, original_player):
                raise _InventoryMoveNotSubmitted("unobserved")

        def before_send():
            nonlocal original_chest, original_player
            check_storage_write()
            if _range_window_current is not None:
                check_range_window()
            else:
                if window.container_type != "ANVIL" and self.window is not window:
                    raise RuntimeError("container window closed or changed before the transfer was sent")
                if self.window is window and (
                    self._layout_token is not layout
                    or self._ordinary_chest_replaced()
                    or self._block_transfer_endpoint(chest_slot, domain=container_name) != block_endpoint
                ):
                    raise RuntimeError("container transfer endpoint changed before submission")
            if entity_container is not None:
                entity_container.require_visible()
            if blockers:
                if self.window is not window or self._slots is None:
                    raise RuntimeError("container window closed or changed before the transfer was sent")
                if slots_unconfirmed():
                    raise RuntimeError("container transfer slots need a fresh server observation")
                prepare_request()
            if window.container_type == "ANVIL":
                before_anvil_transfer()
            if _expected_slots is not None and _range_window_current is None:
                original_chest, original_player = expected_endpoints()

        if exact_block and not _queued and self._window_open_block_name != "minecraft:chest":
            stop_watching = self._watch_transfer_block(window.position, observe_target)
        check_at_write = (exact_block and not _queued or _range_window_current is not None
                          or strict_slot_count is not None or opening_pair is not None or fixed_storage or smithing
                          or (block_endpoint is not None and block_endpoint.ender_session is not None))
        try:
            on_overlap = mark_equipment_overlap if equipment else on_range_overlap
            return await self.inventory._request_item_stack(
                request, apply_equipment if equipment else apply_shulker if shulker_range else apply,
                timeout=timeout, queued=_queued, before_send=before_send,
                _endpoints=endpoints, _range_step=_expected_slots is not None,
                _wait_for=blockers, _on_unconfirmed=mark_smithing_uncertain if smithing else on_overlap,
                _on_slot_observed=observe_pending_slot if equipment or brewing or _on_unconfirmed is not None else None,
                _at_write=before_write if check_at_write else None,
                _exclusive_exchange=exclusive_range or exact_animal or smithing,
                _on_failed_submission=mark_smithing_uncertain if smithing else None,
            )
        finally:
            if stop_watching is not None:
                stop_watching()

    def _can_plan_container_slot(self, index: int) -> bool:
        endpoint = self._block_transfer_endpoint(index)
        return endpoint is not None and not self._transfer_slot_is_unconfirmed(index, endpoint)

    def _known_container_cursor_slot(self, index: int):
        item = None if self._slots is None else self._slots.get(index)
        return item if _valid_transfer_stack(item) and self._can_plan_container_slot(index) else None

    def _can_plan_container_slot_write(self, index: int, *, exclusive_only: bool = True) -> bool:
        entity = self._entity_container
        block_endpoint = self._block_transfer_endpoint(index) if entity is None else None
        endpoint = block_endpoint if entity is None else (entity.instance, index)
        return (endpoint is not None and not self._transfer_slot_is_unconfirmed(index, block_endpoint)
                and (self.inventory is None or not self.inventory._has_submitted_request(
                    (endpoint,), exclusive_only=exclusive_only,
                )))

    async def _move_within_container(self, window, source, destination, amount, *, domain, timeout, expected,
                                     window_is_current, on_submitted, on_confirmed, entity=None):
        indices = source, destination
        originals = dict(zip(indices, expected, strict=True))
        cart = entity is not None and entity.actor_type == "minecraft:chest_minecart"
        if entity is None:
            anchor, target_endpoint = (self._block_transfer_endpoint(index, domain=domain) for index in indices)
            endpoints = (anchor, target_endpoint)
            if None in endpoints:
                raise _InventoryMoveNotSubmitted("window_changed")
        else:
            endpoints = tuple((entity.instance, index) for index in indices)
            if originals[source].net_id_variant == originals[destination].net_id_variant:
                raise _InventoryMoveNotSubmitted("unobserved")
        indexed_endpoints = dict(zip(endpoints, indices, strict=True))
        slot_count = self._window_slot_count
        halves = self._window_chest_halves if slot_count == 54 else None
        inventory = self.inventory
        if inventory._requests_for_endpoints(endpoints):
            raise _InventoryMoveNotSubmitted("unconfirmed")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        address = b.FullContainerName(name=b.ContainerEnumName[domain], dynamic_id=None)
        request_id = inventory._allocate_request_id()
        origin, target = (
            cereal.SlotInfoData(full_container_name=address, slot=index,
                                net_id_variant=int(originals[index].net_id_variant or 0))
            for index in indices
        )
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.PlaceActionData(amount=amount, source=origin, destination=target)],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observations = {}
        conflicted = False

        def at_write():
            if self._fixed_storage_write_expired(window) or not window_is_current():
                raise _InventoryMoveNotSubmitted("window_changed")
            own = inventory._pending_requests[request_id]
            if any(pending is not own for pending in inventory._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("unconfirmed")
            # A replaced descriptor is a newer observation even when its values repeat.
            if any(self._slots.get(index) is not originals[index] or (
                not self._can_plan_container_slot(index) if entity is None
                else self._transfer_slot_is_unconfirmed(index, None)
            ) for index in indices):
                raise _InventoryMoveNotSubmitted("unobserved")
            if cart:
                inventory._unconfirmed_swap_slots.update(endpoints)
            on_submitted(own.reply)

        def mark_entity_slots_unconfirmed():
            # A repeated pre-move descriptor does not resolve a possible write.
            repeated = [index for index in indices if _same_slot(self._slots.get(index), originals[index])]
            if cart:
                inventory._unconfirmed_swap_slots.update((entity.instance, index) for index in repeated)
            else:
                self._unconfirmed_transfer_slots.update(repeated)

        def mark_conflict():
            nonlocal conflicted
            if entity is not None:
                pending = inventory._pending_requests.get(request_id)
                if pending is not None and not pending.submitted:
                    return
                if window_is_current():
                    mark_entity_slots_unconfirmed()
            conflicted = True

        def observe(endpoint, item):
            index = indexed_endpoints[endpoint]
            if cart and _same_slot(originals[index], item):
                current_cart = self._entity_container
                if (current_cart is not None and current_cart.instance is entity.instance
                        and self._observed_cart_swap_width(self.window, current_cart) == slot_count):
                    inventory._unconfirmed_swap_slots.add(endpoint)
            if not window_is_current():
                return
            if index in observations and not _same_slot(observations[index], item):
                mark_conflict()
            if not _same_slot(originals[index], item):
                observations[index] = item

        def apply(response):
            if response.result.name != "SUCCESS":
                return
            if entity is not None:
                if not window_is_current():
                    return
                groups = response.containers or ()
                corrections = ({index: _exchange_receipt(response, (domain,), index) for index in indices}
                               if not cart or (len(groups) == 1 and len(groups[0].slots) == len(indices)) else {})
            else:
                receipts = {}
                for group in response.containers or ():
                    container = group.full_container_name
                    if container.name == address.name and container.dynamic_id is None:
                        for slot in group.slots:
                            if 0 <= slot.slot < slot_count:
                                receipts.setdefault(slot.slot, []).append(slot)
                corrections = {index: entries[0] for index, entries in receipts.items()
                               if len(entries) == 1 and entries[0].requested_slot == index}
                own = inventory._pending_requests[request_id]
                if not window_is_current():
                    for index in corrections.keys() - originals.keys():
                        self._mark_late_container_overlap(anchor, index, halves=halves, except_request=own)
                    return
            current = {index: self._slots.get(index) for index in indices}
            before = {} if self._slot_observers else None

            def apply_endpoints():
                if conflicted:
                    return None
                receipts = tuple(map(corrections.get, indices))
                if entity is not None:
                    moved = _confirmed_entity_move(
                        originals[source], originals[destination], receipts, amount,
                        ((self._slots, indices), (inventory.slots, ())),
                    )
                elif any(slot is None or (
                    slot.amount and (slot.item_stack_net_id is None or not slot.item_stack_net_id.raw_id)
                ) for slot in receipts):
                    return None
                else:
                    source_reply, destination_reply = receipts
                    moved = originals[source].stack_size - source_reply.amount
                    if not 0 < moved <= amount or moved != destination_reply.amount - originals[destination].stack_size:
                        return None
                if moved is None:
                    return None
                corrected = {index: _response_item(b, originals[index], originals[source], corrections[index])
                             for index in indices}
                if any(current[index] is not originals[index] and not _same_slot(current[index], corrected[index])
                       for index in indices):
                    return None
                for index in indices:
                    if current[index] is originals[index]:
                        self._write_window_correction(index, corrected[index], before)
                return moved

            moved = apply_endpoints()
            if moved is not None:
                if cart:
                    inventory._unconfirmed_swap_slots.difference_update(endpoints)
                on_confirmed(moved)
            elif entity is not None:
                mark_entity_slots_unconfirmed()
            else:
                for endpoint, index in indexed_endpoints.items():
                    if current[index] is originals[index]:
                        self._mark_transfer_slot_unconfirmed(index, endpoint, window_current=True)

            # Unrelated corrections can resolve a known stack, but do not
            # establish that another pending request moved it.
            if entity is None:
                for index, slot in corrections.items():
                    if index in originals:
                        continue
                    observed = self._slots.get(index)
                    updated = None
                    if not slot.amount or (observed is not None and observed.net_id_variant):
                        updated = _correct_observed_item(b, observed, slot)
                    self._write_window_correction(index, updated, before, additional_to=own)
            self._notify_slot_changes(window, before)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _endpoints=frozenset(endpoints), _range_step=True,
            _on_unconfirmed=mark_conflict, _on_slot_observed=observe, _at_write=at_write,
            _exclusive_exchange=entity is not None, _on_failed_submission=mark_conflict if entity is not None else None,
        )

    def close(self) -> None:
        if self._unsubscribe is None:
            return
        self._unsubscribe()
        self._unsubscribe = None
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
            self._unsubscribe_reader_end = None
        self._set_window(None)
        self._unconfirmed_block_slots.clear()
