"""Transfer and organize items in observed inventory and storage slots."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from inspect import isawaitable, iscoroutine
from math import isfinite
from typing import TYPE_CHECKING, Literal

from bedrock_protocol import GameType

from ._stack_limits_2225 import STACK_LIMITS
from .containers import (
    _BREWING_FUEL, _BREWING_INPUT, _BREWING_RESULT, _BREWING_SLOTS, _ENDER_CHEST, _FURNACE_SLOTS, _LLAMA, _PACK_ANIMALS,
    _PAIRED_CHEST_BLOCKS, _PLAYER_CONTAINERS, _SHULKER_BOXES, _SHULKER_CONTAINER, _same_slot, _storage_window_domain,
)
from .inventory import (
    HeldItemStack, _CraftingGridEndpoint, _DAMAGE_ARMOR_SLOTS, _DAMAGE_OFFHAND_SLOT, _InventoryMoveNotSubmitted,
    _normal_armor_fits_slot, _stack_snapshot, _valid_transfer_stack,
)
from .item_user_data import _read_name_only_item_data
from .recipes import _PERSONAL_GRID_SLOTS, _WORKBENCH_GRID_SLOTS

if TYPE_CHECKING:
    from .bot import Bot


_SINGLE_CONTAINER_SIZE = 27
_DOUBLE_CHEST_SIZE = 54
_TRANSFER_BLOCKS = ("minecraft:chest", "minecraft:barrel")
_UTILITY_BLOCK_LAYOUTS = {
    "DISPENSER": ("minecraft:dispenser", 9),
    "DROPPER": ("minecraft:dropper", 9),
    "HOPPER": ("minecraft:hopper", 5),
}
_PLAYER_SIZE = 36
_HOTBAR_SIZE = 9
_MAX_STEP = 255
_BREWING_CURSOR_MATERIALS = {_BREWING_INPUT: "minecraft:nether_wart", _BREWING_FUEL: "minecraft:blaze_powder"}
_SPECIAL_WEARABLE_ARMOR_SLOTS = {"minecraft:carved_pumpkin": 0, "minecraft:elytra": 1}

# Inputs of the protocol 2225 vanilla r26_u6 smoker and blast_furnace recipes.
_SPECIALIZED_FURNACE_INPUTS = {
    kind: frozenset(f"minecraft:{name}" for name in names.split())
    for kind, names in {
        "SMOKER": "beef chicken cod kelp mutton porkchop potato rabbit salmon",
        "BLAST_FURNACE": """
            ancient_debris chainmail_boots chainmail_chestplate chainmail_helmet chainmail_leggings coal_ore
            copper_axe copper_boots copper_chestplate copper_helmet copper_hoe copper_horse_armor copper_leggings
            copper_nautilus_armor copper_ore copper_pickaxe copper_shovel copper_spear copper_sword
            deepslate_coal_ore deepslate_copper_ore deepslate_diamond_ore deepslate_emerald_ore deepslate_gold_ore
            deepslate_iron_ore deepslate_lapis_ore deepslate_redstone_ore diamond_ore emerald_ore gold_ore
            golden_axe golden_boots golden_chestplate golden_helmet golden_hoe golden_horse_armor golden_leggings
            golden_nautilus_armor golden_pickaxe golden_shovel golden_spear golden_sword
            iron_axe iron_boots iron_chestplate iron_helmet iron_hoe iron_horse_armor iron_leggings iron_nautilus_armor
            iron_ore iron_pickaxe iron_shovel iron_spear iron_sword lapis_ore nether_gold_ore quartz_ore
            raw_copper raw_gold raw_iron redstone_ore
        """,
    }.items()
}


@dataclass(frozen=True, slots=True)
class RangeTransferStep:
    """Requested movement and its matching server evidence, when available.

    After a wait times out or is cancelled, a request ID without a verdict
    identifies a request that may still complete. It does not confirm a write.
    """

    source_slot: int
    destination_slot: int
    requested: int
    confirmed: int | None
    request_id: int | None
    verdict: str | None


@dataclass(frozen=True, slots=True)
class RangeTransferResult:
    """Attempted steps through completion or the first terminal outcome."""

    requested: int
    steps: tuple[RangeTransferStep, ...]
    stop_reason: str

    @property
    def confirmed_count(self) -> int:
        """Total quantity established by the matching server verdicts."""
        return sum(step.confirmed for step in self.steps if step.confirmed is not None)


def _check_range(slots: range, limit: int, name: str, *, start: int = 0) -> None:
    if not isinstance(slots, range) or slots.step != 1 or not start <= slots.start <= slots.stop <= limit:
        raise ValueError(f"{name} must be a forward half-open range within {start}..{limit}")


def _known_slots(slots, indices):
    known = {}
    for index in indices:
        stack = slots.get(index)
        if stack is None:
            continue
        if (stack.id == 0 and stack.stack_size == 0
                or stack.id and stack.net_id_variant and 0 < stack.stack_size <= _MAX_STEP):
            known[index] = stack
    return known


def _merge_key(stack):
    return stack.id, stack.aux_value, stack.block_runtime_id, bytes(stack.user_data_buffer)


def _same_occupied_stack_net_id(first, second):
    return first.id != 0 and second.id != 0 and first.net_id_variant == second.net_id_variant


def _registered_stack_limit(bot: Bot, item_id: int) -> int | None:
    registry = bot.item_registry
    return None if registry is None else STACK_LIMITS.get(registry.name_for_id(item_id))


def _brewing_material_guard(bot: Bot, cursor, expected_name: str) -> Callable[[], None]:
    def matches():
        registry = bot.item_registry
        return (registry is not None and registry.name_for_id(cursor.id) == expected_name
                and cursor.stack_size <= STACK_LIMITS[expected_name])

    if not matches():
        raise ValueError("this brewing-stand slot requires an observed stack of " + expected_name)

    def check():
        if not matches():
            raise _InventoryMoveNotSubmitted("unconfirmed")

    return check


def _plan_step(source, destination, item_id, remaining, limit, source_slots, destination_slots, *,
               match=None, window_is_current=None, writable_source=None, writable_destination=None,
               exact_source=None):
    if exact_source is not None and _stack_snapshot(source.get(source_slots.start)) != replace(
        exact_source, count=remaining,
    ):
        return "unconfirmed"
    candidates = []
    for index, stack in source.items():
        if stack.id != item_id:
            continue
        if match is not None:
            selected = match(_stack_snapshot(stack))
            if isawaitable(selected):
                if iscoroutine(selected):
                    selected.close()
                raise TypeError("match must be a synchronous predicate")
            selected = bool(selected)
            if window_is_current is not None and not window_is_current():
                return "window_changed"
            if not selected:
                continue
        candidates.append((index, _merge_key(stack), writable_source is None or index in writable_source))
    source_unknown = len(source) < len(source_slots)
    if not candidates:
        return "unobserved" if source_unknown else "source_exhausted"

    empty = None
    first_writable = next((origin for origin, _, writable in candidates if writable), None)
    capacity_unknown = False
    blocked = False
    for target, stack in destination.items():
        target_writable = writable_destination is None or target in writable_destination
        if stack.id == 0:
            if not target_writable or first_writable is None:
                blocked = True
            elif empty is None:
                empty = target
            continue
        key = _merge_key(stack)
        for origin, source_key, origin_writable in candidates:
            if exact_source is not None and key[:-1] == source_key[:-1] and not (key[-1] and source_key[-1]):
                capacity_unknown = True
                break
            if key != source_key:
                continue
            if exact_source is not None and _same_occupied_stack_net_id(source[origin], stack):
                continue
            if limit is None:
                capacity_unknown = True
                break
            spare = limit - stack.stack_size
            if spare > 0:
                if origin_writable and target_writable:
                    return origin, target, min(remaining, source[origin].stack_size, spare)
                blocked = True
                continue
            break

    if empty is not None:
        return first_writable, empty, min(remaining, source[first_writable].stack_size)
    if blocked:
        # A feasible step is still waiting for slot observations or ownership.
        return "unconfirmed"
    if source_unknown or len(destination) < len(destination_slots) or capacity_unknown:
        return "unobserved"
    return "destination_full"


def _receipt_slot(response, names, index: int):
    matches = [slot for group in response.containers or ()
               if group.full_container_name.name.name in names
               for slot in group.slots if slot.slot == index]
    return matches[0] if len(matches) == 1 else None


def _receipt_count(response, names, index: int) -> int | None:
    slot = _receipt_slot(response, names, index)
    return None if slot is None else int(slot.amount)


def _receipt_stack(stack: HeldItemStack, slot) -> HeldItemStack:
    net_id = slot.item_stack_net_id
    return replace(stack, count=int(slot.amount), net_id=stack.net_id if net_id is None else int(net_id.raw_id))


async def _drop_cursor_item(bot: Bot, *, whole_stack: bool, timeout: float):
    if type(whole_stack) is not bool:
        raise ValueError("whole_stack must be a boolean")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    inventory, containers, window = bot._inventory, bot._containers, bot.open_window
    if (inventory is None or containers is None or window is None or inventory._cursor_window is not window
            or bot.protocol.number != 2225 or bot.game_mode != GameType.SURVIVAL):
        raise RuntimeError("dropping the cursor requires a current protocol 2225 window in survival mode")
    chest = window.container_type == "CONTAINER" and window.entity_unique_id == -1
    width = containers._ordinary_chest_width(window) if chest else None
    if width is None and not containers._is_personal_inventory_window(window):
        raise RuntimeError("open your personal inventory or an observed ordinary chest before dropping the cursor")
    layout = containers._layout_token

    def window_is_current():
        return (inventory._cursor_window is window and (not chest or (
            containers._layout_token is layout and containers._ordinary_chest_width(window) == width
        )))

    return await inventory._drop_cursor_item(
        window, whole_stack=whole_stack, timeout=timeout, window_is_current=window_is_current,
    )


def _is_survival_cursor_workstation(bot: Bot, window) -> bool:
    inventory, containers = bot._inventory, bot._containers
    return (inventory is not None and containers is not None and window is not None
            and bot.protocol.number == 2225 and bot.game_mode == GameType.SURVIVAL
            and inventory._cursor_window is window and containers._cursor_workstation_is_current(window))


async def _click_window_slot(bot: Bot, slot: int, *, area: str, button: str, timeout: float):
    if area not in ("inventory", "container", "crafting", "armor", "offhand"):
        raise ValueError("area must be 'inventory', 'container', 'crafting', 'armor' or 'offhand'")
    if button not in ("left", "right"):
        raise ValueError("button must be 'left' or 'right'")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    chest_slot = area == "container"
    crafting_slot = area == "crafting"
    armor_slot = area == "armor"
    offhand_slot = area == "offhand"
    inventory, window, containers = bot._inventory, bot.open_window, bot._containers
    workbench = window is not None and window.container_type == "WORKBENCH"
    if crafting_slot:
        slots = _WORKBENCH_GRID_SLOTS if workbench else _PERSONAL_GRID_SLOTS
    elif armor_slot:
        slots = range(len(_DAMAGE_ARMOR_SLOTS))
    elif offhand_slot:
        slots = range(1)
    else:
        slots = range(_DOUBLE_CHEST_SIZE if chest_slot else _PLAYER_SIZE)
    if type(slot) is not int or slot not in slots:
        raise ValueError(f"slot must be within {slots.start}..{slots.stop - 1} for {area}")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    if (inventory is None or window is None or inventory._cursor_window is not window
            or bot.protocol.number != 2225):
        raise RuntimeError("open a supported protocol 2225 inventory or container window before clicking")
    furnace_window = window.container_type in _FURNACE_SLOTS
    brewing_window = window.container_type == "BREWING_STAND"
    workstation = furnace_window or brewing_window
    furnace = chest_slot and furnace_window
    brewing = chest_slot and brewing_window
    if workstation:
        eligible = area in ("inventory", "container") and _is_survival_cursor_workstation(bot, window)
        if furnace_window and (not eligible or furnace and slot >= len(_FURNACE_SLOTS[window.container_type])):
            raise RuntimeError("clicking requires a main inventory slot or slot 0, 1 or 2 of a current ordinary "
                               "furnace, smoker or blast furnace in survival mode")
        if brewing_window and (not eligible or brewing and slot >= len(_BREWING_SLOTS)):
            raise RuntimeError("clicking requires a main inventory or workstation slot of a current ordinary "
                               "brewing stand in survival mode")
    brewing_result = False
    brewing_material = None
    if brewing:
        domain = _BREWING_SLOTS[slot]
        brewing_result = domain == _BREWING_RESULT
        brewing_material = _BREWING_CURSOR_MATERIALS.get(domain)
        if brewing_result and button != "left":
            raise RuntimeError("clicking a brewing-stand bottle requires a left click with an empty cursor")
    furnace_input = furnace and slot == 0
    furnace_result = furnace and slot == 2
    if furnace_result and button != "left" and window.container_type != "FURNACE":
        raise ValueError("clicking a furnace result requires a left click with an empty cursor")
    crafting = bot._recipes if crafting_slot else None
    if crafting_slot:
        if not (containers._is_personal_inventory_window(window) or containers._is_workbench_window(window)):
            raise RuntimeError("open the personal inventory or a workbench before clicking a crafting slot")
        if bot.game_mode != GameType.SURVIVAL:
            raise RuntimeError("clicking a crafting grid requires survival mode")
    if armor_slot or offhand_slot:
        if not containers._is_personal_inventory_window(window) or bot.game_mode != GameType.SURVIVAL:
            raise RuntimeError(f"clicking {area} requires an open personal inventory in survival mode")
    mode_sensitive = crafting_slot or armor_slot or offhand_slot or workstation
    if mode_sensitive:
        mode_generation = inventory._game_mode_generation()
    chest = window.container_type == "CONTAINER"
    if chest_slot and not (chest or workstation):
        raise RuntimeError("open an observed ordinary chest or furnace before clicking a container slot")
    width = containers._ordinary_chest_width(window) if chest else None
    if chest and width is None:
        raise RuntimeError("clicking requires a current ordinary chest and its complete slot layout")
    if chest_slot and chest and slot >= width:
        raise ValueError(f"slot must be within 0..{width - 1} for this chest")
    layout = containers._layout_token if chest or workstation else None

    def window_is_current():
        return (inventory._cursor_window is window
                and (not mode_sensitive or inventory._game_mode_generation() is mode_generation)
                and (not (chest or workstation) or containers._layout_token is layout)
                and (not chest or containers._ordinary_chest_width(window) == width)
                and (not workstation or _is_survival_cursor_workstation(bot, window)))

    if crafting_slot:
        peer_endpoint = _CraftingGridEndpoint(id(window), slot, personal=not workbench)
        peer = crafting._known_grid_slot(window, slot)
    elif armor_slot:
        peer_endpoint = _DAMAGE_ARMOR_SLOTS[slot]
        peer = inventory._known_armor_transfer_slot(slot)
    elif offhand_slot:
        peer_endpoint = _DAMAGE_OFFHAND_SLOT
        peer = inventory._known_offhand_transfer_slot()
    elif chest_slot:
        peer_endpoint = containers._block_transfer_endpoint(slot)
        peer = containers._known_container_cursor_slot(slot)
    else:
        peer_endpoint = (None, slot)
        peer = inventory._known_main_transfer_slot(slot)
    if peer_endpoint is None:
        raise RuntimeError("could not identify the clicked slot")
    if inventory._requests_for_endpoints(((id(window), 0), peer_endpoint)):
        raise RuntimeError("a clicked slot has an unsettled item-stack request")
    cursor = inventory._cursor_item
    if not (_valid_transfer_stack(cursor) and _valid_transfer_stack(peer)):
        raise RuntimeError("clicking requires observed cursor and slot descriptions with valid stack network IDs")
    if _same_occupied_stack_net_id(cursor, peer):
        raise RuntimeError("occupied clicked slots require distinct stack network IDs")

    right = button == "right"
    take = not cursor.id
    if furnace_result and not take:
        raise ValueError("clicking a furnace result requires an empty cursor")
    if brewing_result:
        if not take:
            raise RuntimeError("clicking a brewing-stand bottle requires a left click with an empty cursor")
        if peer.id and peer.stack_size != 1:
            raise RuntimeError("clicking a brewing-stand bottle requires an observed single-item result")
    peer_container = containers if chest_slot else None
    validate_at_write = None
    if brewing_material is not None:
        if take:
            raise RuntimeError("placing a brewing material requires an occupied cursor")
        if not right and not peer.id:
            raise ValueError("left-clicking a brewing material slot requires a compatible destination stack")
        validate_at_write = _brewing_material_guard(bot, cursor, brewing_material)
    ingredients = _SPECIALIZED_FURNACE_INPUTS.get(window.container_type) if furnace_input else None
    if ingredients is not None and not take:
        def ingredient_name():
            registry = bot.item_registry
            return None if registry is None else registry.name_for_id(cursor.id)

        name = ingredient_name()
        if name not in ingredients:
            raise ValueError("the held item has no known recipe for this furnace input")

        def check_ingredient_name():
            if ingredient_name() != name:
                raise _InventoryMoveNotSubmitted("furnace ingredient registry changed before click submission")

        validate_at_write = check_ingredient_name
    if armor_slot:
        occupied = tuple(item for item in (cursor, peer) if item.id)

        def armor_names():
            registry = bot.item_registry
            return tuple(None if registry is None else registry.name_for_id(item.id) for item in occupied)

        names = armor_names()
        special_move = len(occupied) == 1 and _SPECIAL_WEARABLE_ARMOR_SLOTS.get(names[0]) == slot
        if (any(item.stack_size != 1 for item in occupied)
                or (not special_move and any(not _normal_armor_fits_slot(name, slot) for name in names))):
            raise ValueError("clicking armor requires single pieces of ordinary armor matching the selected slot")

        def check_armor_names():
            if armor_names() != names:
                raise _InventoryMoveNotSubmitted("armor item registry changed before click submission")

        validate_at_write = check_armor_names
        if cursor.id == peer.id and _merge_key(cursor) == _merge_key(peer):
            return None
    if take:
        if not peer.id:
            return None
        amount = (peer.stack_size + 1) // 2 if right else peer.stack_size
    elif not peer.id:
        amount = 1 if right else cursor.stack_size
    else:
        source_key, target_key = _merge_key(cursor), _merge_key(peer)
        if source_key != target_key:
            if brewing_material is not None:
                raise ValueError("placing a brewing material requires compatible stacks")
            if furnace_input:
                raise ValueError("clicking a furnace input cannot swap incompatible stacks")
            if furnace:
                raise ValueError("clicking furnace fuel cannot swap incompatible stacks")
            same_item = cursor.id == peer.id
            if workstation and same_item:
                raise ValueError("clicking main inventory with an occupied workstation cursor requires compatible stacks")
            if same_item:
                if crafting_slot or armor_slot or offhand_slot:
                    raise RuntimeError("cannot determine click compatibility for these item descriptions")
                source_name = _read_name_only_item_data(source_key[-1])
                target_name = _read_name_only_item_data(target_key[-1])
                if (source_key[:-1] != target_key[:-1] or source_name is None
                        or target_name is None or source_name == target_name):
                    raise RuntimeError("cannot determine click compatibility for these item descriptions")
            return await inventory._swap_cursor_with_slot(
                window, slot, timeout=timeout, containers=peer_container, crafting=crafting, window_check=window_is_current,
                armor=armor_slot, offhand=offhand_slot, deadline=deadline,
                allow_same_item=same_item, validate_at_write=validate_at_write,
            )

        def merge_amount():
            limit = _registered_stack_limit(bot, cursor.id)
            if limit is None or peer.stack_size > limit:
                raise RuntimeError("clicking requires a known stack capacity")
            return min(1 if right else cursor.stack_size, limit - peer.stack_size)

        amount = merge_amount()
        if not amount:
            return None
        if furnace_input and not right and amount < cursor.stack_size:
            raise ValueError("clicking a furnace input requires room for the entire stack")
        if brewing_material is not None and not right and amount < cursor.stack_size:
            raise ValueError("left-clicking a brewing material slot requires room for the entire cursor stack")

        check_ingredient = validate_at_write

        def check_merge_amount():
            if check_ingredient is not None:
                check_ingredient()
            if merge_amount() != amount:
                raise _InventoryMoveNotSubmitted("stack capacity changed before click submission")

        validate_at_write = check_merge_amount

    return await inventory._move_cursor_step(
        window, slot, amount, take=take, peer_item=peer, cursor_item=cursor, timeout=timeout,
        window_is_current=window_is_current, containers=peer_container, crafting=crafting,
        armor=armor_slot, offhand=offhand_slot, furnace=furnace,
        deadline=deadline, strict=True, validate_at_write=validate_at_write,
    )


def _organization_window(bot: Bot, timeout: float, *, cursor: bool = False):
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    inventory, containers, window = bot._inventory, bot._containers, bot.open_window
    if (inventory is None or containers is None or window is None
            or bot.protocol.number != 2225 or bot.game_mode != GameType.SURVIVAL):
        raise RuntimeError("open a supported protocol 2225 window in survival mode")
    width = None
    storage_name = containers._window_open_block_name
    personal = containers._is_personal_inventory_window(window)
    workbench = cursor and containers._is_workbench_window(window)

    def storage_width():
        if window.container_type != "CONTAINER" or window.entity_unique_id != -1:
            return None
        if not cursor and (storage_name in ("minecraft:barrel", _ENDER_CHEST) or storage_name in _SHULKER_BOXES):
            return _SINGLE_CONTAINER_SIZE if containers._storage_window_is_current(window, storage_name) else None
        return containers._ordinary_chest_width(window)

    if not (personal or workbench):
        width = storage_width()
        if width is None:
            raise RuntimeError("organization requires a personal inventory or a supported observed storage window")
    layout = containers._layout_token
    mode = inventory._game_mode_generation()

    def current():
        return (bot._inventory is inventory and bot._containers is containers and containers.window is window
                and bot.game_mode == GameType.SURVIVAL and not containers._window_close_requested
                and containers._layout_token is layout
                and inventory._game_mode_generation() is mode and (width is None or storage_width() == width)
                and (not cursor or inventory._cursor_window is window))

    if not current():
        raise RuntimeError("the organization window is no longer current")
    return inventory, containers, window, width, current


def _organization_slots(area: str, width: int | None) -> range:
    if area == "inventory":
        return range(_PLAYER_SIZE)
    if area != "container":
        raise ValueError("area must be 'inventory' or 'container'")
    if width is None:
        raise RuntimeError("the window has no supported storage slots")
    return range(width)


async def _quick_move_window_slot(bot: Bot, slot: int, *, area: str, timeout: float) -> RangeTransferResult:
    inventory, containers, _, width, current = _organization_window(bot, timeout)
    if type(slot) is not int or slot not in _organization_slots(area, width):
        raise ValueError("slot is outside the selected organization area")
    into_container = area == "inventory"
    read = inventory._known_main_transfer_slot if into_container else containers._known_container_cursor_slot
    item = _stack_snapshot(read(slot))
    if item is None:
        return RangeTransferResult(0, (), "unobserved")
    if not item.count:
        return RangeTransferResult(0, (), "source_exhausted")
    registry = bot.item_registry
    name = None if registry is None else registry.name_for_id(item.item_id)
    if name is None:
        return RangeTransferResult(item.count, (), "unobserved")
    source = range(slot, slot + 1)
    if width is None:
        destination = range(_HOTBAR_SIZE, _PLAYER_SIZE) if slot < _HOTBAR_SIZE else range(_HOTBAR_SIZE)
        return await _transfer_within(
            bot, item=name, count=item.count, source_slots=source, destination_slots=destination,
            match=None, timeout=timeout, in_container=False, exact_source=item, window_guard=current,
        )
    return await _transfer_range(
        bot, direction="put" if into_container else "take", item=name, count=item.count,
        source_slots=source, destination_slots=range(width if into_container else _PLAYER_SIZE),
        match=None, timeout=timeout, exact_source=item, window_guard=current,
    )


async def _swap_window_slot_with_hotbar(bot: Bot, slot: int, hotbar_slot: int, *, area: str, timeout: float):
    if type(hotbar_slot) is not int or not 0 <= hotbar_slot < _HOTBAR_SIZE:
        raise ValueError("hotbar_slot must be within 0..8")
    inventory, containers, _, width, current = _organization_window(bot, timeout)
    if type(slot) is not int or slot not in _organization_slots(area, width):
        raise ValueError("slot is outside the selected organization area")
    if area == "inventory" and slot == hotbar_slot:
        return None
    read = inventory._known_main_transfer_slot if area == "inventory" else containers._known_container_cursor_slot
    selected, hotbar = read(slot), inventory._known_main_transfer_slot(hotbar_slot)
    if selected is None or hotbar is None:
        raise RuntimeError("the swap requires two confirmed organization slots")
    if _same_occupied_stack_net_id(selected, hotbar):
        raise RuntimeError("occupied swap slots require distinct stack network IDs")
    selected_key, hotbar_key = _merge_key(selected), _merge_key(hotbar)
    if (not selected.id and not hotbar.id) or (
        selected.stack_size == hotbar.stack_size and selected_key[-1] and selected_key == hotbar_key
    ):
        return None
    if area == "inventory":
        source, destination = (slot, hotbar_slot) if selected.id else (hotbar_slot, slot)
        return await inventory.swap_items(source, destination, timeout=timeout, _checked_window=current)
    if selected.id and hotbar.id:
        return await containers.swap_items(
            slot, hotbar_slot, other_area="inventory", timeout=timeout, _window_check=current,
        )
    into_container = bool(hotbar.id)
    source, destination = (hotbar_slot, slot) if into_container else (slot, hotbar_slot)
    expected = (hotbar, selected) if into_container else (selected, hotbar)
    reply = await containers._transfer(
        source, destination, expected[0].stack_size, into_container=into_container, timeout=timeout,
        block_container=_storage_window_domain(containers._window_open_block_name), _expected_slots=expected,
        _expected_slot_count=width, _range_window_current=current, _require_stack_identity=True,
    )
    if reply is None:
        raise RuntimeError("a swap slot has an unsettled item-stack request")
    return reply


async def _organize_cursor(
    bot: Bot, slots: Sequence[int], *, area: str, mode: Literal["one", "even", "collect"], timeout: float,
) -> RangeTransferResult:
    inventory, containers, window, width, current = _organization_window(bot, timeout, cursor=True)
    bounds = _organization_slots(area, width)
    if not isinstance(slots, Sequence):
        raise TypeError("slots must be an ordered sequence")
    indices = tuple(slots)
    if any(type(index) is not int or index not in bounds for index in indices) or len(set(indices)) != len(indices):
        raise ValueError("slots must be distinct indices within the selected organization area")
    cursor = inventory._cursor_item
    if inventory._requests_for_endpoints(((id(window), 0),)):
        return RangeTransferResult(0, (), "unconfirmed")
    if not _valid_transfer_stack(cursor):
        return RangeTransferResult(0, (), "unobserved")
    if not cursor.id or not indices:
        return RangeTransferResult(0, (), "complete")
    limit = _registered_stack_limit(bot, cursor.id)
    if limit is None or cursor.stack_size > limit:
        return RangeTransferResult(0, (), "unobserved")
    collect = mode == "collect"
    remaining = limit - cursor.stack_size if collect else cursor.stack_size
    if not remaining:
        return RangeTransferResult(0, (), "complete")
    source_key = _merge_key(cursor)
    # Empty bytes can be produced by a verdict that has no item descriptor.
    if collect and not source_key[-1]:
        return RangeTransferResult(0, (), "unobserved")
    peer_container = containers if area == "container" else None
    read = containers._known_container_cursor_slot if peer_container else inventory._known_main_transfer_slot
    selected = []
    for index in indices:
        if not remaining:
            break
        peer = read(index)
        if peer is None or _same_occupied_stack_net_id(cursor, peer):
            return RangeTransferResult(0, (), "unobserved")
        peer_key = _merge_key(peer) if peer.id and (collect or peer.stack_size < limit) else None
        if peer_key is not None and peer_key[:-1] == source_key[:-1] and not (peer_key[-1] and source_key[-1]):
            return RangeTransferResult(0, (), "unobserved")
        compatible = peer_key == source_key
        if collect:
            if compatible:
                amount = min(remaining, peer.stack_size)
                selected.append((index, peer, amount))
                remaining -= amount
        elif not peer.id or compatible:
            selected.append((index, peer, limit - peer.stack_size))
            if mode == "one" and len(selected) == remaining:
                break

    if not collect and selected:
        share = 1 if mode == "one" else remaining // len(selected)
        selected = [(index, peer, min(capacity, share)) for index, peer, capacity in selected] if share else []

    requested = sum(amount for _, _, amount in selected)
    steps = []

    def result(reason):
        return RangeTransferResult(requested, tuple(steps), reason)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    expected_cursor = _stack_snapshot(cursor)
    try:
        for index, peer, amount in selected:
            if not current():
                return result("window_changed")
            cursor = inventory._cursor_item
            if _stack_snapshot(cursor) != expected_cursor or _stack_snapshot(read(index)) != _stack_snapshot(peer):
                return result("unconfirmed")
            time_left = deadline - loop.time()
            if time_left <= 0:
                raise TimeoutError("cursor organization timed out before the next step")
            source, destination = (index, 0) if collect else (0, index)
            step = RangeTransferStep(source, destination, amount, None, None, None)
            steps.append(step)
            confirmed = None

            def validate():
                if _registered_stack_limit(bot, cursor.id) != limit:
                    raise _InventoryMoveNotSubmitted("unconfirmed")

            def confirm(moved, cursor_after):
                nonlocal confirmed, expected_cursor
                confirmed, expected_cursor = moved, cursor_after

            def record_reply(reply):
                verdict = reply.result.name
                steps[-1] = replace(step, request_id=int(reply.client_request_id.raw_id), verdict=verdict,
                                    confirmed=confirmed if verdict == "SUCCESS" else 0)
                if not current():
                    return "window_changed"
                if verdict != "SUCCESS":
                    return "rejected"
                if confirmed != amount:
                    return "unconfirmed"
                return None

            try:
                reply = await inventory._move_cursor_step(
                    window, index, amount, take=collect, peer_item=peer, cursor_item=cursor,
                    timeout=time_left, window_is_current=current, containers=peer_container, strict=True,
                    deadline=deadline, on_confirmed=confirm, require_stack_identity=True, validate_at_write=validate,
                )
            except _InventoryMoveNotSubmitted as aborted:
                steps.pop()
                return result(str(aborted))
            except (TimeoutError, asyncio.CancelledError, ConnectionError) as error:
                if (reply := getattr(error, "_item_stack_response", None)) is not None:
                    record_reply(reply)
                elif (request_id := getattr(error, "_item_stack_request_id", None)) is not None:
                    steps[-1] = replace(step, request_id=request_id)
                raise
            if (stop := record_reply(reply)) is not None:
                return result(stop)
        return result("complete")
    except (Exception, asyncio.CancelledError) as error:
        error.transfer_progress = result("cancelled" if isinstance(error, asyncio.CancelledError) else "unconfirmed")
        raise


async def _transfer_cursor(
    bot: Bot, slots: int | range, *, mode: Literal["take", "take_half", "place_one", "return"],
    area: Literal["inventory", "container"] = "inventory", timeout: float,
) -> RangeTransferResult:
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    take = mode in ("take", "take_half")
    place_one = mode == "place_one"
    if area not in ("inventory", "container"):
        raise ValueError("destination_area must be 'inventory' or 'container'")
    to_chest_slot = area == "container"
    slot_limit = _DOUBLE_CHEST_SIZE if to_chest_slot else _PLAYER_SIZE
    if take or place_one:
        if type(slots) is not int or not 0 <= slots < slot_limit:
            name = "source_slot" if take else "destination_slot"
            slot_area = "chest" if to_chest_slot else "main inventory"
            raise ValueError(f"{name} must be a {slot_area} slot within 0..{slot_limit - 1}")
        if place_one:
            slots = range(slots, slots + 1)
    else:
        _check_range(slots, slot_limit, "destination_slots")

    inventory, window = bot._inventory, bot.open_window
    containers = bot._containers
    chest = (window is not None and window.container_type == "CONTAINER" and containers is not None
             and containers._window_open_block_name == "minecraft:chest")
    workbench = window is not None and window.container_type == "WORKBENCH" and not to_chest_slot
    personal = not to_chest_slot and containers is not None and containers._is_personal_inventory_window(window)
    returning_to_main = mode == "return" and not to_chest_slot
    workstation = _is_survival_cursor_workstation(bot, window)
    attached_inventory = workstation and not to_chest_slot
    furnace_return = attached_inventory and returning_to_main and window.container_type in _FURNACE_SLOTS
    brewing = (workstation and place_one and to_chest_slot and window.container_type == "BREWING_STAND")
    brewing_material = None
    if brewing:
        if slots.start < len(_BREWING_SLOTS):
            brewing_material = _BREWING_CURSOR_MATERIALS.get(_BREWING_SLOTS[slots.start])
        if brewing_material is None:
            raise RuntimeError("placing a brewing material requires the input or fuel slot")
    workstation = attached_inventory or brewing
    block_window = ((chest or workbench or workstation) and window.position is not None
                    and window.entity_unique_id == -1 and bot.protocol.number == 2225)
    if inventory is None or not (personal or block_window):
        if returning_to_main:
            raise RuntimeError("open a protocol 2225 workbench, observed ordinary chest, personal inventory "
                               "or current ordinary furnace, smoker, blast furnace or brewing stand in survival mode "
                               "to return the cursor to main inventory")
        raise RuntimeError("open a protocol 2225 workbench, observed ordinary chest, personal inventory "
                           "or current ordinary brewing stand or furnace in survival mode for main inventory cursor transfers")
    chest_width = containers._ordinary_chest_width(window) if chest else None
    layout = containers._layout_token if chest or workstation else None
    mode_generation = inventory._game_mode_generation() if workstation else None
    if to_chest_slot and chest_width is not None:
        if take and slots >= chest_width:
            raise ValueError(f"source_slot must be within 0..{chest_width - 1} for this chest")
        if not take:
            _check_range(slots, chest_width, "destination_slot" if place_one else "destination_slots")

    def window_is_current():
        return (inventory._cursor_window is window
                and (not (chest or workstation) or containers._layout_token is layout)
                and (not chest or chest_width is not None and containers._ordinary_chest_width(window) == chest_width)
                and (not workstation or (inventory._game_mode_generation() is mode_generation
                                         and _is_survival_cursor_workstation(bot, window))))

    steps = []
    read_peer = containers._known_container_cursor_slot if to_chest_slot else inventory._known_main_transfer_slot
    writable = containers._can_plan_container_slot_write if to_chest_slot else inventory._can_plan_main_slot_write
    peer_item = read_peer(slots) if take and (not chest or chest_width is not None) else None
    cursor_item = inventory._cursor_item
    source_item = peer_item if take else cursor_item
    source_count = 0 if source_item is None else int(source_item.stack_size)
    requested = source_count
    if mode == "take_half":
        requested = (source_count + 1) // 2
    elif place_one:
        requested = 1

    def result(reason):
        return RangeTransferResult(requested, tuple(steps), reason)

    if inventory._cursor_window is not window:
        return result("window_changed")
    if inventory._requests_for_endpoints(((id(window), 0),)):
        return result("unconfirmed")
    if chest and (containers._ordinary_chest_replaced() or containers._window_chest_pair_changed):
        return result("window_changed")
    if chest and chest_width is None:
        return result("unobserved")
    if source_item is None or cursor_item is None:
        return result("unobserved")
    if take and cursor_item.stack_size:
        return result("cursor_occupied")
    if not source_count:
        return result("source_exhausted" if take or place_one else "complete")

    item_id = int(source_item.id)
    check_material = _brewing_material_guard(bot, cursor_item, brewing_material) if brewing_material is not None else None
    limit = None if attached_inventory else _registered_stack_limit(bot, item_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    remaining = requested
    expected_cursor = _stack_snapshot(cursor_item)
    try:
        while remaining:
            if not window_is_current():
                return result("window_changed")
            cursor_item = inventory._cursor_item
            if _stack_snapshot(cursor_item) != expected_cursor:
                return result("unconfirmed")
            if take:
                index, amount = slots, requested
            else:
                destinations = {index: item for index in slots
                                if (item := read_peer(index)) is not None}
                if attached_inventory:
                    limit = _registered_stack_limit(bot, item_id)
                writable_destinations = {
                    index for index, item in destinations.items()
                    if writable(index, exclusive_only=False)
                    and not (workstation and _same_occupied_stack_net_id(cursor_item, item))
                }
                plan = _plan_step({0: cursor_item}, destinations, item_id, remaining, limit, range(1), slots,
                                  writable_destination=writable_destinations)
                if isinstance(plan, str):
                    return result(plan)
                _, index, amount = plan
                peer_item = destinations[index]
            time_left = deadline - loop.time()
            if time_left <= 0:
                raise TimeoutError("cursor transfer timed out before the next step")

            origin, target = (index, 0) if take else (0, index)
            step = RangeTransferStep(origin, target, amount, None, None, None)
            steps.append(step)
            confirmed = None

            def record_submission(request_id):
                steps[-1] = replace(step, request_id=request_id)

            def confirm(moved, cursor_after):
                nonlocal confirmed, expected_cursor
                confirmed, expected_cursor = moved, cursor_after

            def validate_station_placement():
                if check_material is not None:
                    check_material()
                if peer_item.id:
                    current_limit = _registered_stack_limit(bot, item_id)
                    if current_limit is None or peer_item.stack_size + amount > current_limit:
                        raise _InventoryMoveNotSubmitted("unconfirmed")

            def record_reply(reply):
                verdict = reply.result.name
                current = window_is_current()
                count = 0 if current and verdict != "SUCCESS" else confirmed
                steps[-1] = replace(step, request_id=int(reply.client_request_id.raw_id), verdict=verdict,
                                    confirmed=count)
                if not current:
                    return "window_changed"
                if verdict != "SUCCESS":
                    return "rejected"
                return "unconfirmed" if confirmed is None else None

            try:
                reply = await inventory._move_cursor_step(
                    window, index, amount, take=take, peer_item=peer_item, cursor_item=cursor_item,
                    timeout=time_left, on_submitted=record_submission, on_confirmed=confirm,
                    window_is_current=window_is_current, containers=containers if to_chest_slot else None,
                    strict=workstation, furnace=furnace_return,
                    validate_at_write=validate_station_placement if workstation and not take else None,
                )
            except _InventoryMoveNotSubmitted as stopped:
                steps.pop()
                return result(str(stopped))
            except (TimeoutError, asyncio.CancelledError) as error:
                if (reply := getattr(error, "_item_stack_response", None)) is not None:
                    record_reply(reply)
                raise

            if (stop := record_reply(reply)) is not None:
                return result(stop)
            remaining -= confirmed
        return result("complete")
    except (Exception, asyncio.CancelledError) as error:
        error.transfer_progress = result("cancelled" if isinstance(error, asyncio.CancelledError) else "unconfirmed")
        raise


async def transfer_range(
    bot: Bot,
    *,
    direction: Literal["take", "put"],
    item: str,
    count: int,
    source_slots: range,
    destination_slots: range,
    match: Callable[[HeldItemStack], bool] | None = None,
    timeout: float = 15,
) -> RangeTransferResult:
    """Move a registered item between the open storage window and main inventory.

    A double chest uses the 54-slot order reported by its active window.
    On protocol 2225, ender chests and vanilla shulker boxes need an observed
    block at open and all 27 slots.
    Chest minecarts and chest watercraft require matching 27-slot windows.
    Hopper minecarts require matching 5-slot windows.
    Dispensers and droppers require matching 9-slot windows. A block hopper
    requires a matching 5-slot window and an observed powered state.
    A tracked chested donkey or mule needs its full 16-slot equipment window
    on protocol 2225. Only cargo slots in range(1, 16) are transferable.
    A chested llama needs its full observed strength-based layout. Its cargo
    starts at slot 1 and ends before the window size.
    Optional match is a pure synchronous predicate on immutable source stacks
    with the requested item ID. It can run again before planning each step.
    A window change during matching stops the transfer before the next send.
    Fill compatible observed stacks first, then use observed empty slots.
    A step overlapping an in-flight transfer stops with unconfirmed progress.
    A predicate error carries transfer_progress for prior steps on the original
    exception. A wait error also carries progress from replies already applied
    by the reader. A step with confirmed=None may still receive its server verdict.
    """
    return await _transfer_range(
        bot, direction=direction, item=item, count=count, source_slots=source_slots,
        destination_slots=destination_slots, match=match, timeout=timeout,
    )


async def transfer_item(
    bot: Bot,
    *,
    direction: Literal["take", "put"],
    item: str,
    count: int,
    match: Callable[[HeldItemStack], bool] | None = None,
    timeout: float = 15,
) -> RangeTransferResult:
    """Move up to count of a registered item between the active container and main inventory.

    Use the same storage windows as transfer_range. Wait for the open window's
    contents, then use its full slot range and all 36 main inventory slots.
    Animal cargo starts at slot 1, after the saddle or decor slot.
    The timeout covers the content wait and all item requests. A replacement
    window stops the operation, and a zero count completes immediately.
    The optional match and server-confirmed result follow transfer_range.
    """
    return await _transfer_range(
        bot, direction=direction, item=item, count=count, match=match, timeout=timeout, whole_window=True,
    )


async def _transfer_range(
    bot: Bot, *, direction: Literal["take", "put"], item: str, count: int,
    source_slots: range | None = None, destination_slots: range | None = None,
    match: Callable[[HeldItemStack], bool] | None, timeout: float,
    whole_window: bool = False,
    before_write: Callable[[int], None] | None = None,
    on_confirmed: Callable[[int, HeldItemStack], None] | None = None,
    exact_source: HeldItemStack | None = None,
    window_guard: Callable[[], bool] | None = None,
) -> RangeTransferResult:
    if direction not in ("take", "put"):
        raise ValueError("direction must be take or put")
    if not isinstance(item, str) or not item:
        raise ValueError("item must be a nonempty registered name")
    if type(count) is not int or count < 0:
        raise ValueError("count must be a nonnegative integer")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    if match is not None and not callable(match):
        raise TypeError("match must be callable")
    into_container = direction == "put"
    if not whole_window:
        _check_range(source_slots, _PLAYER_SIZE if into_container else _DOUBLE_CHEST_SIZE, "source_slots")
        _check_range(destination_slots, _DOUBLE_CHEST_SIZE if into_container else _PLAYER_SIZE, "destination_slots")
    if count == 0:
        return RangeTransferResult(0, (), "complete")

    steps = []

    def result(reason):
        return RangeTransferResult(count, tuple(steps), reason)

    def mark_unconfirmed():
        nonlocal overlapped
        overlapped = True

    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if whole_window else None
        window = bot.open_window
        if window is None or window.container_type not in ("CONTAINER", "HORSE", *_UTILITY_BLOCK_LAYOUTS):
            raise RuntimeError("open a supported storage container before transferring items")
        containers, inventory = bot._containers, bot._inventory
        entity = containers._entity_container
        animal_cargo = window.container_type == "HORSE"
        entity_slot_count = None if entity is None else entity.slot_count(window)
        if animal_cargo:
            if (entity is None or entity.actor_type not in (*_PACK_ANIMALS, _LLAMA)
                    or entity.entity_id != window.entity_unique_id or bot.protocol.number != 2225):
                raise RuntimeError("open a supported storage container before transferring items")
            if not entity.is_visible() or containers._window_close_requested:
                return result("window_changed")
            entity_slot_count = containers._animal_cargo_slot_count(window, entity)
            if entity_slot_count is None:
                return result("unobserved")
        utility_layout = _UTILITY_BLOCK_LAYOUTS.get(window.container_type)
        if window.container_type == "HOPPER" and window.entity_unique_id != -1:
            if entity_slot_count is None:
                raise RuntimeError("the active hopper window must be bound to a hopper minecart")
            if not entity.is_visible():
                return result("window_changed")
            utility_layout = None
        block_slots, player_slots = (
            (destination_slots, source_slots) if into_container else (source_slots, destination_slots)
        )
        container_range_name = "destination_slots" if into_container else "source_slots"

        if utility_layout is not None:
            utility_name, utility_width = utility_layout
            if window.entity_unique_id != -1 or window.position is None or entity is not None:
                raise RuntimeError("the active window must identify a block storage container")
            if not whole_window:
                _check_range(block_slots, utility_width, container_range_name)
            observed = containers._observed_window_block_state(window)
            if observed is None:
                return result("unobserved")
            if observed.name != utility_name:
                raise RuntimeError(f"the active window must match an observed {utility_name} block")
            if utility_name == "minecraft:hopper":
                powered = observed.properties.get("toggle_bit")
                if powered == 0:
                    raise RuntimeError("the block hopper must be powered before transferring items")
                if powered != 1:
                    return result("unobserved")

        def utility_is_current():
            if containers._entity_container is not None:
                return False
            observed = containers._observed_window_block_state(window)
            return (observed is not None and observed.name == utility_name
                    and (utility_name != "minecraft:hopper" or observed.properties.get("toggle_bit") == 1))

        ender = containers._tracks_ender_chest(window)
        shulker = containers._tracked_shulker_name(window)
        guarded_block = _ENDER_CHEST if ender else shulker
        if containers._fixed_storage_write_expired(window):
            return result("window_changed")
        slot_count = containers._observed_window_slot_count(window)
        if whole_window and slot_count is None:
            try:
                await containers.wait_for_slots(timeout=deadline - loop.time(), _expected_window=window)
            except _InventoryMoveNotSubmitted as stopped:
                return result(str(stopped))
            if bot._containers is not containers or bot._inventory is not inventory or containers.window is not window:
                return result("window_changed")
            if utility_layout is not None and not utility_is_current():
                return result("window_changed")
            slot_count = containers._observed_window_slot_count(window)
        tracked_pair = containers._observed_paired_chest_halves(window) is not None
        if tracked_pair and not containers._paired_chest_window_is_current(window):
            if (slot_count == _DOUBLE_CHEST_SIZE or containers._window_chest_pair_changed
                    or containers._window_close_requested):
                return result("window_changed")
            if containers._observed_window_block_name(window) == "minecraft:chest":
                return result("unobserved")
        if utility_layout is not None:
            if slot_count is None:
                return result("unobserved")
            if slot_count != utility_width:
                raise RuntimeError(f"the active {utility_name} window has an unsupported slot count")
        elif window.entity_unique_id == -1:
            if window.position is None:
                raise RuntimeError("open an ordinary chest or barrel before transferring items")
            if not whole_window and slot_count == _SINGLE_CONTAINER_SIZE:
                _check_range(block_slots, slot_count, container_range_name)
            block_name = containers._observed_window_block_name(window)
            if block_name is None or slot_count is None:
                return result("unobserved")
            if block_name == _ENDER_CHEST or block_name in _SHULKER_BOXES:
                if block_name != guarded_block:
                    return result("unobserved")
                if containers._storage_block_replaced:
                    return result("window_changed")
                if slot_count != _SINGLE_CONTAINER_SIZE:
                    storage = "ender chest" if ender else "shulker box"
                    raise RuntimeError(f"the active {storage} must report all 27 slots")
            elif block_name not in _TRANSFER_BLOCKS:
                raise RuntimeError("the active window must be an ordinary chest or barrel, "
                                   "or an observed ender chest or vanilla shulker box")
            elif slot_count != _SINGLE_CONTAINER_SIZE and (block_name != "minecraft:chest"
                                                            or slot_count != _DOUBLE_CHEST_SIZE):
                raise RuntimeError("the active chest or barrel has an unsupported slot count")
        else:
            if entity is not None and (containers._entity_container is not entity or not entity.is_visible()):
                return result("window_changed")
            if entity_slot_count is None:
                raise RuntimeError("open an ordinary chest or barrel, or a bound chest minecart, hopper minecart, or chest boat")
            if not whole_window:
                _check_range(block_slots, entity_slot_count, container_range_name, start=1 if animal_cargo else 0)
            if slot_count is None:
                return result("unobserved")
            if slot_count != entity_slot_count:
                raise RuntimeError("the active entity container has an unsupported slot count")
            if animal_cargo and not containers._equipment_layout_is_known(entity_slot_count):
                return result("unobserved")
        if whole_window:
            block_slots, player_slots = range(1 if animal_cargo else 0, slot_count), range(_PLAYER_SIZE)
            source_slots, destination_slots = (
                (player_slots, block_slots) if into_container else (block_slots, player_slots)
            )
        layout = containers._layout_token
        # The active double chest can gain a more precise physical pairing
        # without a new window or slot count. Capture each half before matching.
        paired_endpoints = ()
        if (match is not None or exact_source is not None) and entity is None and slot_count == _DOUBLE_CHEST_SIZE:
            paired_endpoints = tuple((slot, containers._block_transfer_endpoint(slot))
                                     for slot in (0, _SINGLE_CONTAINER_SIZE))

        def window_is_current():
            return (bot._containers is containers and bot._inventory is inventory
                    and containers.window is window and containers._layout_token is layout
                    and (window_guard is None or window_guard())
                    and not containers._ordinary_chest_replaced()
                    and (guarded_block is None or (not containers._window_close_requested
                                                   and containers._storage_window_is_current(window, guarded_block)))
                    and (not tracked_pair or containers._paired_chest_window_is_current(window))
                    and (utility_layout is None or utility_is_current())
                    and (not animal_cargo or (containers._animal_cargo_slot_count(window, entity) == entity_slot_count
                                               and containers._equipment_layout_is_known(entity_slot_count)))
                    and (entity is None or (containers._entity_container is entity and entity.is_visible())))

        registry = bot.item_registry
        item_id = None if registry is None else registry.id_for_name(item)
        if not item_id:
            return result("unobserved")

        remaining = count
        limit = STACK_LIMITS.get(item) if bot.protocol.number == 2225 else None
        if deadline is None:
            deadline = loop.time() + timeout
        exclusive_only = guarded_block is None and not animal_cargo
        strict_receipts = shulker is not None or animal_cargo

        def check_cargo_write(request_id: int):
            if loop.time() >= deadline:
                raise TimeoutError("range transfer timed out before the next step")
            if before_write is not None:
                before_write(request_id)

        while remaining:
            if containers._fixed_storage_write_expired(window) or not window_is_current():
                return result("window_changed")
            block = bot.container_slots
            if block is None:
                return result("unobserved")
            player = _known_slots(bot.inventory_slots, player_slots)
            predicted = inventory.client_slots()
            player = {index: stack for index, stack in player.items()
                      if not inventory._swap_slots_need_observation(((None, index),))
                      and _same_slot(stack, predicted.get(index))
                      and (not animal_cargo or containers._equipment_player_slot_is_known(index, stack))}
            block = _known_slots(block, block_slots)
            if entity is None and inventory._unconfirmed_swap_slots:
                block = {index: stack for index, stack in block.items() if not inventory._swap_slots_need_observation(
                    (containers._block_transfer_endpoint(index),)
                )}
            source, destination = (player, block) if into_container else (block, player)
            player_writable = {index for index in player
                               if inventory._can_plan_main_slot_write(index, exclusive_only=exclusive_only)}
            block_writable = {index for index in block
                              if containers._can_plan_container_slot_write(index, exclusive_only=exclusive_only)}
            source_writable, destination_writable = (
                (player_writable, block_writable) if into_container else (block_writable, player_writable)
            )
            plan = _plan_step(source, destination, item_id, remaining, limit, source_slots, destination_slots,
                              match=match, window_is_current=window_is_current,
                              writable_source=source_writable, writable_destination=destination_writable,
                              exact_source=exact_source)
            if any(containers._block_transfer_endpoint(slot) != endpoint for slot, endpoint in paired_endpoints):
                return result("window_changed")
            if isinstance(plan, str):
                return result(plan)
            origin, target, amount = plan
            time_left = deadline - loop.time()
            if time_left <= 0:
                raise TimeoutError("range transfer timed out before the next step")

            source_stack, destination_stack = source[origin], destination[target]
            source_before = source_stack.stack_size
            destination_before = destination_stack.stack_size
            identity = None if on_confirmed is None else _stack_snapshot(
                destination_stack if destination_before else source_stack,
            )
            container_name = (_SHULKER_CONTAINER if shulker else
                              containers._container_slot_name(window, target if into_container else origin))
            step = RangeTransferStep(origin, target, amount, None, None, None)
            steps.append(step)
            overlapped = False
            strict_confirmation = None

            def confirm_range_step(moved, destination_receipt):
                nonlocal strict_confirmation
                strict_confirmation = moved, destination_receipt

            def record_reply(reply):
                observed = replace(step, request_id=int(reply.client_request_id.raw_id), verdict=reply.result.name)
                steps[-1] = observed
                if observed.verdict != "SUCCESS":
                    steps[-1] = replace(observed, confirmed=0)
                    return None
                if overlapped:
                    return None
                if strict_receipts:
                    if strict_confirmation is not None:
                        steps[-1] = replace(observed, confirmed=strict_confirmation[0])
                    return strict_confirmation

                # Receipt counts belong to the request, independently of current slots.
                block_names = (container_name,)
                source_names, destination_names = (
                    (_PLAYER_CONTAINERS, block_names) if into_container else (block_names, _PLAYER_CONTAINERS)
                )
                source_after = _receipt_count(reply, source_names, origin)
                destination_receipt = _receipt_slot(reply, destination_names, target)
                if source_after is None or destination_receipt is None:
                    return None
                moved = source_before - source_after
                if not 0 < moved <= amount or moved != int(destination_receipt.amount) - destination_before:
                    return None
                steps[-1] = replace(observed, confirmed=moved)
                return moved, destination_receipt

            try:
                reply = await containers._transfer(
                    origin, target, amount, into_container=into_container, timeout=time_left,
                    block_container=container_name if entity is None and utility_layout is None else None,
                    _expected_slots=(source_stack, destination_stack),
                    _expected_slot_count=slot_count,
                    _on_unconfirmed=mark_unconfirmed,
                    _range_window_current=(
                        window_is_current if (guarded_block is not None or tracked_pair or whole_window
                                              or utility_layout is not None or entity is not None
                                              or match is not None or before_write is not None
                                              or window_guard is not None) else None
                    ),
                    _before_range_write=check_cargo_write if animal_cargo else before_write,
                    _on_range_confirmed=confirm_range_step if strict_receipts else None,
                    _require_stack_identity=exact_source is not None,
                )
            except _InventoryMoveNotSubmitted as stopped:
                steps.pop()
                return result(str(stopped))
            except (TimeoutError, asyncio.CancelledError, ConnectionError) as error:
                receipt = getattr(error, "_item_stack_response", None)
                if receipt is not None:
                    record_reply(receipt)
                elif (request_id := getattr(error, "_item_stack_request_id", None)) is not None:
                    steps[-1] = replace(step, request_id=request_id)
                raise
            if reply is None:
                # The single-step path declined the conflicting request before sending.
                steps.pop()
                return result("unconfirmed")
            confirmed = record_reply(reply)
            if confirmed is None:
                return result("rejected" if steps[-1].confirmed == 0 else "unconfirmed")
            moved, destination_receipt = confirmed
            if on_confirmed is not None:
                # The matched response establishes identity independently of later slot updates.
                on_confirmed(target, _receipt_stack(identity, destination_receipt))
            remaining -= moved
        return result("complete")
    except (Exception, asyncio.CancelledError) as error:
        error.transfer_progress = result("cancelled" if isinstance(error, asyncio.CancelledError) else "unconfirmed")
        raise


async def transfer_inventory_range(
    bot: Bot,
    *,
    item: str,
    count: int,
    source_slots: range,
    destination_slots: range,
    match: Callable[[HeldItemStack], bool] | None = None,
    timeout: float = 15,
) -> RangeTransferResult:
    """Move a registered item between two ranges of main inventory.

    Open the player inventory or, in protocol 2225 survival, an observed
    ordinary single chest, brewing stand, furnace, smoker or blast furnace.
    Wait for the current window's complete layout. Both ranges use the 36
    main inventory slots.

    Optional match is a pure synchronous predicate on immutable source stacks
    with the requested item ID. It can run again before planning each step.
    Fill compatible observed stacks first, then use observed empty slots.
    Results count matching server corrections to both endpoints. A predicate
    or wait error carries transfer_progress on the original exception.
    """
    return await _transfer_within(
        bot, item=item, count=count, source_slots=source_slots, destination_slots=destination_slots,
        match=match, timeout=timeout, in_container=False,
    )


async def transfer_container_range(
    bot: Bot,
    *,
    item: str,
    count: int,
    source_slots: range,
    destination_slots: range,
    match: Callable[[HeldItemStack], bool] | None = None,
    timeout: float = 15,
) -> RangeTransferResult:
    """Move a registered item between disjoint ranges in an open storage window.

    Use an observed 27-slot ordinary chest, trapped chest, barrel, vanilla
    shulker box or personal ender chest, or a double chest or double trapped
    chest with both halves observed and paired. Observe the ender chest block
    before opening the window. Use the server's 54-slot order for double chests.
    On protocol 2225, a chested donkey or mule needs its complete 16-slot
    window and a chested llama needs its full strength-based layout. Both
    ranges use animal cargo slots starting at 1.
    A visible, bound chest minecart needs all 27 slots, starting at slot 0.
    Fill compatible stacks before empty slots and count only moves
    confirmed by matching corrections to both slots. The optional
    synchronous match and transfer_progress follow transfer_inventory_range.
    """
    return await _transfer_within(
        bot, item=item, count=count, source_slots=source_slots, destination_slots=destination_slots,
        match=match, timeout=timeout, in_container=True,
    )


async def _transfer_within(bot, *, item, count, source_slots, destination_slots, match, timeout, in_container,
                           exact_source=None, window_guard=None):
    if not isinstance(item, str) or not item:
        raise ValueError("item must be a nonempty registered name")
    if type(count) is not int or count < 0:
        raise ValueError("count must be a nonnegative integer")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    if match is not None and not callable(match):
        raise TypeError("match must be callable")
    slot_limit = _DOUBLE_CHEST_SIZE if in_container else _PLAYER_SIZE
    _check_range(source_slots, slot_limit, "source_slots")
    _check_range(destination_slots, slot_limit, "destination_slots")
    if (source_slots and destination_slots and source_slots.start < destination_slots.stop
            and destination_slots.start < source_slots.stop):
        if in_container:
            raise ValueError("container transfer ranges must not overlap")
        raise ValueError("inventory transfer ranges must not overlap")
    if not count:
        return RangeTransferResult(0, (), "complete")

    steps = []

    def result(reason):
        return RangeTransferResult(count, tuple(steps), reason)

    stop_watching = None
    submitted_reply = None

    def retain_watch_until(reply):
        nonlocal submitted_reply
        submitted_reply = reply

    try:
        inventory, containers = bot._inventory, bot._containers
        window = bot.open_window
        kind = "CONTAINER" if in_container else "INVENTORY"
        chest_inventory = (not in_container and containers is not None and window is not None
                           and window.container_type == "CONTAINER" and window.entity_unique_id == -1
                           and window.position is not None and bot.protocol.number == 2225
                           and bot.game_mode == GameType.SURVIVAL
                           and containers._ordinary_chest_width(window) == _SINGLE_CONTAINER_SIZE)
        attached_inventory = not in_container and _is_survival_cursor_workstation(bot, window)
        animal = cart = None
        if in_container and containers is not None and window is not None:
            entity = containers._entity_container
            if entity is not None:
                if window.container_type == "HORSE" and entity.actor_type in (*_PACK_ANIMALS, _LLAMA):
                    animal = entity
                if entity.actor_type == "minecraft:chest_minecart" and bot.protocol.number == 2225:
                    cart = entity if entity.slot_count(window) == _SINGLE_CONTAINER_SIZE else None
        if (inventory is None or containers is None or window is None
                or (window.container_type != kind and animal is None and not (chest_inventory or attached_inventory))):
            target = "a block storage window" if in_container else "the player inventory"
            raise RuntimeError(f"open {target} before transferring items")
        name = domain = None
        paired = False
        storage_entity = animal or cart
        if storage_entity is not None:
            if not storage_entity.is_visible() or containers._window_close_requested:
                return result("window_changed")
            slot_count = (containers._animal_cargo_slot_count(window, animal) if animal is not None
                          else containers._observed_cart_swap_width(window, cart))
            if slot_count is None or not containers._equipment_layout_is_known(slot_count):
                return result("unobserved")
            first_slot = int(animal is not None)
            _check_range(source_slots, slot_count, "source_slots", start=first_slot)
            _check_range(destination_slots, slot_count, "destination_slots", start=first_slot)
            domain = "LEVEL_ENTITY_CONTAINER"
        elif in_container:
            if window.position is None or window.entity_unique_id != -1:
                raise RuntimeError("open a block storage window before transferring items")
            if containers._fixed_storage_write_expired(window) or containers._window_chest_pair_changed:
                return result("window_changed")
            name = containers._observed_window_block_name(window)
            current_name = containers._current_window_block_name(window)
            slot_count = containers._observed_window_slot_count(window)
            if name is None or slot_count is None or current_name is None:
                return result("unobserved")
            opening_pair = containers._observed_paired_chest_halves(window)
            if opening_pair is not None and slot_count != _DOUBLE_CHEST_SIZE:
                return result("unobserved")
            domain = _storage_window_domain(name)
            paired = name in _PAIRED_CHEST_BLOCKS and slot_count == _DOUBLE_CHEST_SIZE
            if (domain is None or (slot_count != _SINGLE_CONTAINER_SIZE and not paired)
                    or (name != "minecraft:chest" and bot.protocol.number != 2225)):
                raise RuntimeError("open a supported storage block with 27 slots or a supported double chest")
            _check_range(source_slots, slot_count, "source_slots")
            _check_range(destination_slots, slot_count, "destination_slots")
            if current_name != name or containers._storage_block_replaced:
                return result("window_changed")
            if name != "minecraft:chest" and containers._storage_block_replaced is None:
                return result("unobserved")
            if paired:
                if opening_pair is None:
                    return result("unobserved")
                if not containers._paired_chest_window_is_current(window):
                    return result("window_changed")
        layout = containers._layout_token
        mode_sensitive = chest_inventory or attached_inventory
        mode_generation = inventory._game_mode_generation() if mode_sensitive else None

        target_replaced = False

        def observe_target(current_name):
            nonlocal target_replaced
            if current_name is not None and current_name != name:
                target_replaced = True

        def window_is_current():
            return (bot._inventory is inventory and bot._containers is containers
                    and containers.window is window and containers._layout_token is layout
                    and (window_guard is None or window_guard())
                    and not target_replaced
                    and (not paired or containers._paired_chest_window_is_current(window))
                    and (not in_container or storage_entity is not None or (not containers._storage_block_replaced
                                                                           and containers._current_window_block_name(window) == name))
                    and (not mode_sensitive or inventory._game_mode_generation() is mode_generation)
                    and (not chest_inventory or containers._ordinary_chest_width(window) == _SINGLE_CONTAINER_SIZE)
                    and (not attached_inventory or _is_survival_cursor_workstation(bot, window))
                    and (animal is None or (containers._animal_cargo_slot_count(window, animal) == slot_count
                                           and containers._equipment_layout_is_known(slot_count)))
                    and (cart is None or (containers._entity_container is cart and not containers._window_close_requested
                                         and containers._observed_cart_swap_width(window, cart) == slot_count)))

        registry = bot.item_registry
        item_id = None if registry is None else registry.id_for_name(item)
        if not item_id:
            return result("unobserved")
        if (in_container and storage_entity is None and not paired and name != _ENDER_CHEST
                and (name != "minecraft:chest" or containers._storage_block_replaced is None)):
            stop_watching = containers._watch_transfer_block(window.position, observe_target)
        limit = STACK_LIMITS.get(item) if bot.protocol.number == 2225 else None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        remaining = count
        while remaining:
            if (in_container and containers._fixed_storage_write_expired(window)) or not window_is_current():
                return result("window_changed")
            if storage_entity is not None:
                slots = containers.slots

                def writable(index):
                    return containers._can_plan_container_slot_write(index, exclusive_only=False)

                def observed(indices):
                    return {index: stack for index in indices if _valid_transfer_stack(stack := slots.get(index))
                            and not containers._transfer_slot_is_unconfirmed(index, None)
                            and (cart is None or not inventory._swap_slots_need_observation(((cart.instance, index),)))}
            elif in_container:
                slots = containers.slots
                writable = containers._can_plan_container_slot_write

                def observed(indices):
                    return {index: stack for index, stack in _known_slots(slots, indices).items()
                            if containers._can_plan_container_slot(index)}
            else:
                slots = inventory.slots
                predicted = inventory.client_slots()
                writable = inventory._can_plan_main_slot_write

                def observed(indices):
                    return {index: stack for index, stack in _known_slots(slots, indices).items()
                            if not inventory._main_transfer_slot_is_unconfirmed(index)
                            and _same_slot(stack, predicted.get(index))}

            source, destination = observed(source_slots), observed(destination_slots)
            plan = _plan_step(source, destination, item_id, remaining, limit, source_slots, destination_slots,
                              match=match, window_is_current=window_is_current if in_container or mode_sensitive else None,
                              writable_source={index for index in source if writable(index)},
                              writable_destination={index for index in destination if writable(index)},
                              exact_source=exact_source)
            if isinstance(plan, str):
                return result(plan)
            origin, target, amount = plan
            time_left = deadline - loop.time()
            if time_left <= 0:
                raise TimeoutError("range transfer timed out before the next step")

            step = RangeTransferStep(origin, target, amount, None, None, None)
            steps.append(step)
            confirmed = None

            def confirm_step(moved):
                nonlocal confirmed
                confirmed = moved

            def record_reply(reply):
                observed = replace(step, request_id=int(reply.client_request_id.raw_id), verdict=reply.result.name,
                                   confirmed=confirmed)
                steps[-1] = observed
                if not window_is_current():
                    return "window_changed"
                if observed.verdict != "SUCCESS":
                    steps[-1] = replace(observed, confirmed=0)
                    return "rejected"
                return "unconfirmed" if confirmed is None else None

            try:
                expected = source[origin], destination[target]
                if in_container:
                    reply = await containers._move_within_container(
                        window, origin, target, amount, domain=domain, timeout=time_left, expected=expected,
                        window_is_current=window_is_current, on_submitted=retain_watch_until,
                        on_confirmed=confirm_step, entity=storage_entity,
                    )
                else:
                    reply = await inventory.move_item(
                        origin, target, amount, timeout=time_left, _window_is_current=window_is_current,
                        _expected_slots=tuple(map(_stack_snapshot, expected)), _on_range_confirmed=confirm_step,
                    )
            except _InventoryMoveNotSubmitted as stopped:
                steps.pop()
                return result(str(stopped))
            except (TimeoutError, asyncio.CancelledError, ConnectionError) as error:
                receipt = getattr(error, "_item_stack_response", None)
                if receipt is not None:
                    record_reply(receipt)
                elif (request_id := getattr(error, "_item_stack_request_id", None)) is not None:
                    steps[-1] = replace(step, request_id=request_id)
                raise
            if reply is None:
                steps.pop()
                return result("unconfirmed")

            stop = record_reply(reply)
            if stop is not None:
                return result(stop)
            remaining -= steps[-1].confirmed
        return result("complete")
    except (Exception, asyncio.CancelledError) as error:
        error.transfer_progress = result("cancelled" if isinstance(error, asyncio.CancelledError) else "unconfirmed")
        raise
    finally:
        if stop_watching is not None:
            if submitted_reply is None or submitted_reply.done():
                stop_watching()
            else:
                # The window also detaches its watches when it closes.
                # A submitted request can still apply a verdict after its caller leaves.
                submitted_reply.add_done_callback(lambda _: stop_watching())
