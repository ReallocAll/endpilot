"""Server-issued crafting recipes, retained across the login/ready boundary."""

import asyncio
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache
from importlib.resources import files
import json
from math import gcd
from operator import index
from typing import TYPE_CHECKING, Literal, Protocol

from .item_registry import vanilla_item_stack_limits
from .compression import PacketConnection
from .inventory import (
    HeldItemStack, _CURSOR_CONTAINER, _MAIN_INVENTORY_SIZE, _PLAYER_CONTAINERS, _CraftingGridEndpoint,
    _InventoryMoveNotSubmitted, _correct_observed_item, _exchange_receipt, _response_item, _single_cursor_receipt,
    _stack_snapshot, _valid_transfer_stack,
)
from .protocol import RawPacket, _supports_feature

if TYPE_CHECKING:
    from .containers import ContainerSlotChange, _ContainerSlotObserver


_RECIPE_KINDS = (
    "shaped_recipes", "shapeless_recipes", "user_data_shapeless_recipes",
    "shapeless_chemistry_recipes", "shaped_chemistry_recipes",
    "smithing_transform_recipes", "smithing_trim_recipes",
)
_CRAFTING_GRID_KINDS = ("shaped_recipes", "shapeless_recipes", "user_data_shapeless_recipes")
_PERSONAL_GRID_SLOTS = range(28, 32)
_WORKBENCH_GRID_SLOTS = range(32, 41)
_ANY_AUX_VALUE = 32767


class RecipeCatalogHandler(Protocol):
    """A factory-owned recipe catalog listener for one Bot session."""

    def close(self) -> None: ...


type RecipeCatalogFactory = Callable[[PacketConnection, tuple[RawPacket, ...]], RecipeCatalogHandler]


@cache
def _vanilla_recipe_tags(protocol: int = 2225) -> dict[str, frozenset[str]]:
    if not _supports_feature(protocol, "ordinary_survival_actions"):
        return {}
    data = files("endpilot").joinpath("data", f"v{protocol}", "recipe-tags.json").read_text(encoding="utf-8")
    return {tag: frozenset(items) for tag, items in json.loads(data).items()}


@dataclass(frozen=True, slots=True)
class RecipeIngredient:
    name: str | None
    tag: str | None
    count: int
    aux_value: int | None = None

    @property
    def _item_name(self) -> str | None:
        # Keep the catalog spelling, e.g. minecraft:bed:6. Inventory and
        # stack requests carry the item name and its aux value separately.
        if self.name and self.aux_value not in (None, _ANY_AUX_VALUE) and self.name.count(":") == 2:
            return self.name.removesuffix(f":{self.aux_value}")
        return self.name


@dataclass(frozen=True, slots=True)
class RecipeResult:
    item_id: int
    name: str | None
    count: int
    aux_value: int
    block_runtime_id: int
    user_data_buffer: bytes


@dataclass(frozen=True, slots=True)
class Recipe:
    recipe_id: str
    net_id: int
    kind: str
    ingredients: tuple[RecipeIngredient, ...]
    results: tuple[RecipeResult, ...]
    tag: str
    width: int | None = None
    height: int | None = None
    shape: tuple[RecipeIngredient | None, ...] | None = None


@dataclass(frozen=True, slots=True)
class RecipeItemAmount:
    """A concrete network item variant and its quantity in a recipe plan."""

    item_id: int
    aux_value: int
    count: int
    name: str | None


@dataclass(frozen=True, slots=True)
class RecipeDeltaPlan:
    """An independent estimate based on the announced recipe and observed materials."""

    recipe: Recipe
    times: int
    materials: tuple[tuple[RecipeItemAmount, ...], ...]
    delta: tuple[RecipeItemAmount, ...]


def _fits_crafting_grid(recipe, size):
    if recipe.tag != "crafting_table" or not recipe.ingredients or recipe.kind not in _CRAFTING_GRID_KINDS:
        return False
    if recipe.kind == "shaped_recipes":
        if (recipe.shape is None or not (1 <= recipe.width <= size and 1 <= recipe.height <= size)
                or len(recipe.shape) != recipe.width * recipe.height):
            return False
    return len(recipe.ingredients) <= size * size


def _validate_multi_result_slots(recipe, slots):
    if any(type(slot) is not int or not 0 <= slot < _MAIN_INVENTORY_SIZE for slot in slots):
        raise ValueError("result destinations must be main inventory slots (0..35)")
    if len(set(slots)) != len(slots):
        raise ValueError("result destinations must be distinct")
    if any(not result.item_id or not result.name for result in recipe.results):
        raise ValueError("all recipe results must have observed item identities")


def _empty_result_destinations(carried, slots):
    destinations = {slot: carried.get(slot) for slot in slots}
    if not all(_observed_empty(item) for item in destinations.values()):
        raise ValueError("result destinations must be observed empty")
    return destinations


def _observed_empty(item):
    return item is not None and not (item.id or item.stack_size or item.net_id_variant)


def _craft_result_actions(binding, recipe, times, destinations, request_id, slot_info, *, to_cursor=False):
    cereal = binding.ItemStackRequestCereal
    output_descriptors = {}
    results, placements = [], []
    multiple = len(destinations) > 1
    for result_index, ((slot, previous), output) in enumerate(zip(destinations.items(), recipe.results)):
        # Recipe data can expose this unsigned runtime ID as a signed int32.
        runtime_id = output.block_runtime_id & 0xFFFFFFFF
        output_descriptors[slot] = binding.SerializedNetworkItemStackDescriptor(
            id=output.item_id, stack_size=output.count * times, aux_value=output.aux_value, net_id_variant=None,
            block_runtime_id=runtime_id, user_data_buffer=output.user_data_buffer,
        )
        results.append(cereal.NetworkItemInstanceDescriptorData(
            item_descriptor=cereal.ItemNameDescriptorData(full_name=output.name or "", aux_value=output.aux_value),
            stack_size=output.count, block_runtime_id=runtime_id, user_data_buffer=output.user_data_buffer,
        ))
        container = _CURSOR_CONTAINER if to_cursor else "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        if multiple:
            placements.append(cereal.CreateActionData(results_index=result_index))
            container = "HOTBAR_CONTAINER" if slot < 9 else "INVENTORY_CONTAINER"
        placements.append(cereal.PlaceActionData(
            amount=output.count * times, source=slot_info("CREATED_OUTPUT_CONTAINER", 50, request_id),
            destination=slot_info(container, slot, int(previous.net_id_variant or 0)),
        ))
    return output_descriptors, cereal.CraftResultsActionData(craft_results=results, num_crafts=times), placements


class Recipes:
    def __init__(self, packets, item_names: dict[int, str], initial_packets=(), inventory=None, containers=None,
                 *, environment=None, vanilla_recipe_tags=False, initial_inventory_packets=(), game_mode_generation=None,
                 _observe_inventory: bool = True, _observe_catalog: bool = True):
        self.packets = packets
        self.item_names = item_names
        self.inventory = inventory
        self.containers = containers
        self.environment = environment
        self._observe_inventory = _observe_inventory
        self._observe_catalog = _observe_catalog
        self._game_mode_generation = game_mode_generation
        protocol = getattr(packets, "protocol", None)
        self._tag_members = (_vanilla_recipe_tags(protocol.number)
                             if _observe_catalog and vanilla_recipe_tags else {})
        self._unlocked: set[str] = set()
        self._grid_slots = {}  # Server-described player UI slots (124), plus confirmed request slots.
        # Write-side invalidation can withdraw an actionable descriptor without changing the last observation.
        self._grid_observations: dict[int, HeldItemStack] = {}
        self._grid_observation_before: dict[int, HeldItemStack | None] = {}
        self._grid_observers: list[_ContainerSlotObserver] = []
        # A semantic change still supersedes a receipt if the slot later returns to its original value.
        self._grid_versions: dict[int, int] = {}
        self._unconfirmed_grid_slots: set[int] = set()
        # Old empty descriptors still support legacy slot reconciliation, but a
        # pending write can make them insufficient evidence for automatic craft.
        self._uncertain_empty_grid_slots: set[int] = set()
        self._grid_window = None if containers is None else containers.window
        self._first_personal_grid_seed = (_observe_inventory
                                         and _supports_feature(getattr(protocol, "number", None), "ordinary_survival_actions")
                                         and self._grid_window is None and initial_inventory_packets is not None)
        self._by_id: dict[str, Recipe] = {}
        self._by_net_id: dict[int, Recipe] = {}
        timeline = getattr(packets, "_timeline", None)
        self._qa_recipe_aliases: dict[str | int, Recipe] | None = (
            {} if _observe_catalog and getattr(timeline, "_retain_legacy_recipes", False) else None
        )
        self._loaded = asyncio.Event()
        # Process login-time packets before switching to the live subscriber.
        for raw in initial_packets:
            self._on_packet(raw)
        if self._first_personal_grid_seed:
            for raw in initial_inventory_packets:
                if raw.packet_id in (protocol.binding.InventoryContentPacket.ID, protocol.binding.InventorySlotPacket.ID):
                    self._on_packet(raw)
        self._unsubscribe = packets.subscribe_raw(self._on_packet)
        subscribe_reader_end = getattr(packets, "subscribe_reader_end", None)
        self._unsubscribe_reader_end = (
            None if subscribe_reader_end is None else subscribe_reader_end(self._on_reader_end)
        )

    def _clear_grid_observations(self):
        self._grid_slots.clear()
        self._grid_observations.clear()
        self._grid_observation_before.clear()
        self._grid_observers.clear()
        self._grid_versions.clear()
        self._unconfirmed_grid_slots.clear()
        self._uncertain_empty_grid_slots.clear()

    def _has_observed_empty_personal_grid(self):
        slots = _PERSONAL_GRID_SLOTS
        return (self._unconfirmed_grid_slots.isdisjoint(slots) and self._uncertain_empty_grid_slots.isdisjoint(slots)
                and all(_observed_empty(self._grid_slots.get(slot)) for slot in slots))

    def _sync_grid_window(self):
        window = None if self.containers is None else self.containers.window
        if self._grid_window is not window:
            # Stock BDS can send the only full personal-grid snapshot before the first open.
            if (self._first_personal_grid_seed and window is not None and window.container_type == "INVENTORY"
                    and self._has_observed_empty_personal_grid()):
                empty = {slot: self._grid_slots[slot] for slot in _PERSONAL_GRID_SLOTS}
                self._clear_grid_observations()
                self._grid_slots.update(empty)
            else:
                self._clear_grid_observations()
            self._first_personal_grid_seed = False
            self._grid_window = window
            if self._grid_layout(window) == _PERSONAL_GRID_SLOTS:
                self._grid_observations.update((slot, _stack_snapshot(item)) for slot, item in self._grid_slots.items())
        return window

    def _grid_layout(self, window):
        containers = self.containers
        if (containers is not None and window is not None and containers.window is window
                and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")):
            if containers._is_personal_inventory_window(window):
                return _PERSONAL_GRID_SLOTS
            if containers._is_workbench_window(window):
                return _WORKBENCH_GRID_SLOTS
        return None

    @property
    def crafting_slots(self) -> dict[int, HeldItemStack] | None:
        self._sync_grid_window()
        return dict(self._grid_observations) if self._grid_observations else None

    def subscribe_crafting_slot_changes(
        self, callback: Callable[["ContainerSlotChange"], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        from .containers import _ContainerSlotObserver

        layout = self._grid_layout(self._sync_grid_window())
        if layout is None:
            raise RuntimeError("no crafting window is open")
        if slot is not None and (type(slot) is not int or slot not in layout):
            raise ValueError(f"active crafting grid slots are {layout.start} through {layout.stop - 1}")
        return PacketConnection._subscribe(self._grid_observers, _ContainerSlotObserver(slot, callback))

    def _set_grid_slot(self, slot, item, *, omitted=False):
        previous = self._grid_slots.get(slot)
        snapshot = _stack_snapshot(item)
        if previous is not item and _stack_snapshot(previous) != snapshot:
            self._grid_versions[slot] = self._grid_versions.get(slot, 0) + 1
        if item is None:
            self._grid_slots.pop(slot, None)
        else:
            self._grid_slots[slot] = item
            self._unconfirmed_grid_slots.discard(slot)
            self._uncertain_empty_grid_slots.discard(slot)

        layout = self._grid_layout(self._grid_window)
        if layout is None or slot not in layout or (not omitted and not _valid_transfer_stack(item)):
            return
        before = self._grid_observations.get(slot)
        if before == snapshot:
            return
        if self._grid_observers:
            self._grid_observation_before.setdefault(slot, before)
        if snapshot is None:
            self._grid_observations.pop(slot, None)
        else:
            self._grid_observations[slot] = snapshot

    def _notify_grid_observers(self):
        before, self._grid_observation_before = self._grid_observation_before, {}
        if not before:
            return
        # Containers depends on the recipe slot ranges. Resolve the event after both modules are loaded.
        from .containers import ContainerSlotChange

        window = self._grid_window
        observers = tuple(self._grid_observers)
        changes = [ContainerSlotChange(window, slot, before[slot], self._grid_observations.get(slot))
                   for slot in sorted(before) if before[slot] != self._grid_observations.get(slot)]
        for change in changes:
            for observer in observers:
                if observer not in self._grid_observers or (observer.slot is not None and observer.slot != change.slot):
                    continue
                try:
                    observer.callback(change)
                except (Exception, asyncio.CancelledError) as error:
                    asyncio.get_running_loop().call_exception_handler({
                        "message": "crafting slot observer failed", "exception": error, "callback": observer.callback,
                    })

    def _grid_slot(self, window, slot):
        if self._sync_grid_window() is window:
            return self._grid_slots.get(slot)
        return None

    def _known_grid_slot(self, window, slot):
        item = self._grid_slot(window, slot)
        if slot not in self._unconfirmed_grid_slots and slot not in self._uncertain_empty_grid_slots:
            return item
        return None

    def _has_observed_empty_grid_slot(self, window, slot):
        return _observed_empty(self._known_grid_slot(window, slot))

    def _invalidate_grid_slot(self, slot):
        self._set_grid_slot(slot, None)
        self._unconfirmed_grid_slots.add(slot)

    def _observe_grid_slot(self, window, slot, item, *, omitted=False):
        if slot in self._unconfirmed_grid_slots and not _valid_transfer_stack(item):
            self._set_grid_slot(slot, None, omitted=omitted)
            self._unconfirmed_grid_slots.add(slot)
        else:
            self._set_grid_slot(slot, item, omitted=omitted)
        if self.inventory is not None and window is not None:
            self.inventory._observe_transfer_slot(_CraftingGridEndpoint(id(window), slot), item)

    def _grid_state(self, slot):
        return _stack_snapshot(self._grid_slots.get(slot)), self._grid_versions.get(slot, 0)

    def _grid_state_is_current(self, window, slot, expected):
        return self._sync_grid_window() is window and self._grid_state(slot) == expected

    def _require_grid_state(self, window, expected, *, changed_message=None):
        if self._sync_grid_window() is not window:
            raise RuntimeError("the crafting window changed before submission")
        if any(self._grid_state(slot) != state for slot, state in expected.items()):
            raise RuntimeError(changed_message or "crafting inputs changed before submission")

    def _require_no_grid_destroy(self, endpoints):
        if any(pending.submitted and any(
            isinstance(endpoint, _CraftingGridEndpoint) and endpoint.destroy
            for endpoint in pending.endpoints
        ) for pending in self.inventory._requests_for_endpoints(endpoints)):
            raise RuntimeError("a crafting input has a pending creative destroy request")

    def _apply_grid_destroy(self, window, slot, expected, reply):
        if not self._grid_state_is_current(window, slot, expected):
            return
        corrections = [row for group in reply.containers or ()
                       if group.full_container_name.name.name == "CRAFTING_INPUT_CONTAINER"
                       and group.full_container_name.dynamic_id is None
                       for row in group.slots if slot in (row.slot, row.requested_slot)]
        if len(corrections) == 1 and corrections[0].slot == corrections[0].requested_slot == slot:
            row = corrections[0]
            if row.amount or row.item_stack_net_id is None or not row.item_stack_net_id.raw_id:
                corrected = _correct_observed_item(self.packets.protocol.binding, self._grid_slots[slot], row)
                if corrected is not None:
                    self._set_grid_slot(slot, corrected)
                    return
        if reply.result.name == "SUCCESS":
            self._invalidate_grid_slot(slot)

    def _on_packet(self, raw) -> None:
        b = self.packets.protocol.binding
        if self._observe_catalog and raw.packet_id == b.CraftingDataPacket.ID:
            self.load(self.packets.protocol.decode(raw))
        elif self._observe_catalog and raw.packet_id == b.ItemRegistryPacket.ID:
            self._refresh_result_names()
        elif self._observe_catalog and raw.packet_id == b.UnlockedRecipesPacket.ID:
            self._load_unlocked(self.packets.protocol.decode(raw))
        elif not self._observe_inventory:
            return
        elif raw.packet_id == b.InventoryContentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.inventory_id) == 124:  # Player-only UI container.
                window = self._sync_grid_window()
                slots = {
                    slot: item for slot, item in enumerate(packet.slots)
                    if 28 <= slot <= 40
                }
                for slot in self._grid_slots.keys() | self._unconfirmed_grid_slots | self._grid_observations.keys() | slots.keys():
                    self._observe_grid_slot(window, slot, slots.get(slot), omitted=slot not in slots)
                self._notify_grid_observers()
        elif raw.packet_id == b.InventorySlotPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.inventory_id) == 124 and 28 <= int(packet.slot) <= 40:
                window = self._sync_grid_window()
                self._observe_grid_slot(window, int(packet.slot), packet.item)
                self._notify_grid_observers()
        elif raw.packet_id == b.InventoryTransactionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            transaction = getattr(packet.variant_transaction, "transaction", None)
            for action in getattr(transaction, "actions", ()):
                source = action.source
                if (source.type.name == "CONTAINER_INVENTORY"
                        and source.container_id is not None
                        and int(source.container_id) == 124 and 28 <= int(action.slot) <= 40):
                    window = self._sync_grid_window()
                    self._observe_grid_slot(window, int(action.slot), action.to_item_descriptor)
            self._notify_grid_observers()
        elif raw.packet_id == b.ItemStackResponsePacket.ID:
            # Inventory applies matching receipts before the grid events are delivered.
            self._sync_grid_window()
            self._notify_grid_observers()
        elif raw.packet_id in (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID):
            self._first_personal_grid_seed = False
            self._clear_grid_observations()
            self._sync_grid_window()
        elif raw.packet_id in (b.ContainerOpenPacket.ID, b.ContainerClosePacket.ID,
                               b.UpdateTradePacket.ID, b.UpdateEquipPacket.ID):
            self._sync_grid_window()

    def _on_reader_end(self, _cause):
        self._first_personal_grid_seed = False
        self._clear_grid_observations()

    def _refresh_result_names(self):
        for recipe_id, recipe in self._by_id.items():
            names = tuple(self.item_names.get(result.item_id) for result in recipe.results)
            if names != tuple(result.name for result in recipe.results):
                updated = replace(recipe, results=tuple(
                    replace(result, name=name) for result, name in zip(recipe.results, names)
                ))
                self._by_id[recipe_id] = self._by_net_id[recipe.net_id] = updated

    def _load_unlocked(self, packet) -> None:
        kinds = type(packet).PacketType
        if packet.packet_type == kinds.INITIALLY_UNLOCKED_RECIPES:
            self._unlocked = set(packet.unlocked_recipes)
        elif packet.packet_type == kinds.NEWLY_UNLOCKED_RECIPES:
            self._unlocked.update(packet.unlocked_recipes)
        elif packet.packet_type == kinds.REMOVE_UNLOCKED_RECIPES:
            self._unlocked.difference_update(packet.unlocked_recipes)
        elif packet.packet_type == kinds.REMOVE_ALL_UNLOCKED_RECIPES:
            self._unlocked.clear()

    @property
    def unlocked_ids(self) -> frozenset[str]:
        return frozenset(self._unlocked)

    def load(self, packet) -> None:
        aliases = self._qa_recipe_aliases
        if packet.clear_recipes:
            self._by_id.clear()
            self._by_net_id.clear()
            if aliases is not None:
                aliases.clear()
        for kind in _RECIPE_KINDS:
            for entry in getattr(packet, kind, ()) or ():
                recipe_id, net_id = getattr(entry, "recipe_id", None), getattr(entry, "net_id", None)
                if recipe_id is None or net_id is None:
                    continue  # A multi-recipe has only a UUID and network ID.
                ingredient_slots = []
                source_ingredients = getattr(entry, "ingredients", None)
                if source_ingredients is None and kind.startswith("smithing_"):
                    source_ingredients = (
                        entry.template_ingredient, entry.base_ingredient, entry.addition_ingredient
                    )
                for ingredient in source_ingredients or ():
                    count = int(ingredient.stack_size)
                    if count <= 0:
                        ingredient_slots.append(None)
                        continue
                    descriptor = ingredient.descriptor or {}
                    aux = (getattr(ingredient, "aux_value", None)
                           if descriptor.keys() in ({"name"}, {"item_tag"}) else None)
                    ingredient_slots.append(RecipeIngredient(
                        descriptor.get("name"), descriptor.get("item_tag"), count, aux,
                    ))
                source_results = getattr(entry, "results", None)
                if source_results is None and kind == "smithing_transform_recipes":
                    source_results = (entry.result,)
                results = tuple(
                    RecipeResult(
                        int(item.id), self.item_names.get(int(item.id)),
                        int(item.stack_size), int(item.aux_value),
                        int(item.block_runtime_id), bytes(item.user_data_buffer),
                    )
                    for item in source_results or ()
                )
                width, height = getattr(entry, "width", None), getattr(entry, "height", None)
                recipe = Recipe(
                    str(recipe_id), int(net_id), kind, tuple(ing for ing in ingredient_slots if ing is not None),
                    results, str(getattr(entry, "tag", "")), width, height,
                    tuple(ingredient_slots) if width is not None and height is not None else None,
                )
                # An incremental update may replace either ID. Keep both indexes consistent.
                old_id = self._by_id.get(recipe.recipe_id)
                if old_id is not None:
                    self._by_net_id.pop(old_id.net_id, None)
                    if aliases is not None:
                        aliases[old_id.net_id] = old_id
                old_net = self._by_net_id.get(recipe.net_id)
                if old_net is not None:
                    self._by_id.pop(old_net.recipe_id, None)
                    if aliases is not None:
                        aliases[old_net.recipe_id] = old_net
                self._by_id[recipe.recipe_id] = recipe
                self._by_net_id[recipe.net_id] = recipe
                if aliases is not None:
                    # Old string and integer keys remain valid until replaced independently.
                    aliases.pop(recipe.recipe_id, None)
                    aliases.pop(recipe.net_id, None)
        self._loaded.set()

    def snapshot(self) -> tuple[Recipe, ...]:
        return tuple(self._by_id.values())

    def get(self, recipe_id: str | int) -> Recipe | None:
        return (self._by_net_id.get(recipe_id) if isinstance(recipe_id, int)
                else self._by_id.get(recipe_id))

    def _get_qa_recipe(self, recipe_id: str | int) -> Recipe | None:
        aliases = self._qa_recipe_aliases
        if aliases is not None and recipe_id in aliases:
            return aliases[recipe_id]
        return self.get(recipe_id)

    def _recipe_grid_size(self, crafting_table: bool, grid_size: Literal[2, 3] | None) -> int:
        if grid_size is not None:
            if not isinstance(grid_size, int) or grid_size not in (2, 3):
                raise ValueError("grid_size must be 2, 3 or None")
            if grid_size == 3 and not crafting_table:
                raise ValueError("grid_size=3 requires crafting_table=True")
            return grid_size
        window = None if self.containers is None else self.containers.window
        return 3 if crafting_table and window is not None and window.container_type == "WORKBENCH" else 2

    def _grid_recipes(self, item: str, aux_value: int | None, size: int):
        name = item if ":" in item else f"minecraft:{item}"
        for recipe in self._by_id.values():
            if not _fits_crafting_grid(recipe, size):
                continue
            output = sum(result.count for result in recipe.results if result.name == name
                         and (aux_value is None or aux_value == result.aux_value))
            if output > 0:
                yield recipe, output

    def recipes_all(self, item: str, aux_value: int | None = None, *,
                    crafting_table: bool = True, grid_size: Literal[2, 3] | None = None) -> tuple[Recipe, ...]:
        size = self._recipe_grid_size(crafting_table, grid_size)
        return tuple(recipe for recipe, _ in self._grid_recipes(item, aux_value, size))

    def recipes_for(self, item: str, aux_value: int | None = None, min_result_count: int = 1, *,
                    crafting_table: bool = True, grid_size: Literal[2, 3] | None = None) -> tuple[Recipe, ...]:
        size = self._recipe_grid_size(crafting_table, grid_size)
        requested = index(min_result_count)
        if requested <= 0:
            raise ValueError("min_result_count must be positive")
        limited = None if self.environment is None else self.environment.limited_crafting
        if limited is None or self.inventory is None:
            return ()
        materials = self._observed_materials()
        return tuple(
            recipe for recipe, output in self._grid_recipes(item, aux_value, size)
            if (not limited or recipe.recipe_id in self._unlocked)
            and self._allocate_materials(recipe, materials, (requested + output - 1) // output) is not None
        )

    def _material_slot_is_observed(self, slot: int) -> bool:
        inventory = self.inventory
        return (not inventory._main_transfer_slot_is_unconfirmed(slot)
                and slot not in inventory._count_observation_gaps
                and slot not in inventory._drop_key_counts)

    def _observed_materials(self) -> Counter[tuple[str, int, int]]:
        materials = Counter()
        for slot, stack in self.inventory.slots.items():
            if not 0 <= slot < _MAIN_INVENTORY_SIZE or not self._material_slot_is_observed(slot):
                continue
            item_id = int(stack.id)
            name = self.item_names.get(item_id) if item_id else None
            if name and stack.stack_size > 0:
                materials[name, int(stack.aux_value), item_id] += int(stack.stack_size)
        return materials

    def plan_delta(self, recipe_id: str | int, times: int) -> RecipeDeltaPlan | None:
        recipe = self.get(recipe_id)
        if (recipe is None or self.inventory is None or recipe.kind not in _CRAFTING_GRID_KINDS
                or recipe.tag != "crafting_table" or not recipe.ingredients or not recipe.results
                or any(result.item_id == 0 or result.count <= 0 for result in recipe.results)):
            return None

        allocation = self._allocate_materials(recipe, self._observed_materials(), times)
        if allocation is None:
            return None
        selected = tuple(
            tuple(RecipeItemAmount(item_id, aux, count, name) for (name, aux, item_id), count in group)
            for group in allocation
        )
        delta = Counter()
        for group in selected:
            for item in group:
                delta[item.item_id, item.aux_value] -= item.count
        for result in recipe.results:
            delta[result.item_id, result.aux_value] += result.count * times
        return RecipeDeltaPlan(recipe, times, selected, tuple(
            RecipeItemAmount(item_id, aux, count, self.item_names.get(item_id))
            for (item_id, aux), count in delta.items()
        ))

    def _allocate_materials(self, recipe: Recipe, materials: Counter, crafts: int, *, whole_positions: bool = True):
        # Each inventory variant contributes a single shared capacity, even if
        # several ingredients can use it. Keys start with name and aux and can
        # also retain the actual item ID. A common unit avoids subdividing
        # equally sized requirements when planning multiple crafts.
        unit = gcd(*(ingredient.count for ingredient in recipe.ingredients)) if whole_positions else 1
        if unit > 1:
            materials = Counter({variant: count // unit for variant, count in materials.items()})
        positions = {}
        for slot, ingredient in enumerate(recipe.ingredients):
            count = ingredient.count // unit
            names = (self._tag_members.get(ingredient.tag, ()) if ingredient.tag is not None
                     else (ingredient._item_name,))
            variants = tuple(
                item for item, amount in materials.items()
                if amount >= count and item[0] in names
                and ingredient.aux_value in (_ANY_AUX_VALUE, item[1])
            )
            if not variants or (not whole_positions and count > 1 and len(variants) > 1):
                # Automatic crafting keeps its handling of ambiguous multi-item requirements.
                return None
            # Positions needing the same count from the same concrete variants
            # are interchangeable during planning. Retain their output order.
            key = count, variants, None if whole_positions else slot
            positions.setdefault(key, []).append(slot)

        demands = []
        batches = []
        limits = {}
        for group, ((count, variants, _), slots) in enumerate(positions.items()):
            batch = count if whole_positions else 1
            demand = count * crafts * len(slots)
            demands.append(demand)
            batches.append(batch)
            capacity = 0
            for variant in variants:
                upper = min(demand, materials[variant]) // batch * batch
                limits[group, variant] = (0, upper)
                capacity += upper
            if capacity < demand:
                return None
        if sum(demands) > materials.total():
            return None

        candidates = [limits]
        while candidates:
            limits = candidates.pop()
            allocation = self._material_flow(materials, demands, limits)
            if allocation is None:
                continue
            split = next((
                (slot, variant, used) for slot, group in enumerate(allocation) if batches[slot] > 1
                for variant, used in group if used % batches[slot]
            ), None)
            if split is None:
                break

            # Every legal use lies in one of these two intervals. Re-solve
            # against the same shared supplies to reroute competing positions.
            slot, variant, used = split
            edge = slot, variant
            lower, upper = limits[edge]
            batch = batches[slot]
            below = used // batch * batch
            candidates.append(limits | {edge: (lower, below)})
            candidates.append(limits | {edge: (below + batch, upper)})
        else:
            return None

        # Both the group allocations and each original position are whole
        # batches, so distributing these amounts needs no per-craft expansion.
        selected = [()] * len(recipe.ingredients)
        for ((count, _, _), slots), group in zip(positions.items(), allocation, strict=True):
            supplies = deque(group)
            for slot in slots:
                needed = count * crafts
                used = []
                while needed:
                    variant, available = supplies.popleft()
                    amount = min(needed, available)
                    used.append((variant, amount * unit))
                    needed -= amount
                    if amount < available:
                        supplies.appendleft((variant, available - amount))
                selected[slot] = tuple(used)
        return tuple(selected)

    @staticmethod
    def _material_flow(materials, demands, limits):
        source, sink = object(), object()
        edges = defaultdict(dict)
        available = dict(materials)
        remaining = list(demands)
        for (slot, variant), (lower, _) in limits.items():
            available[variant] -= lower
            remaining[slot] -= lower
        if min(available.values(), default=0) < 0 or min(remaining, default=0) < 0:
            return None
        edges[source].update(available)
        for (slot, variant), (lower, upper) in limits.items():
            edges[variant][slot] = upper - lower
        for slot, demand in enumerate(remaining):
            edges[slot][sink] = demand
        needed = sum(remaining)

        while needed:
            parent = {source: None}
            queue = deque([source])
            while queue and sink not in parent:
                node = queue.popleft()
                for neighbor, capacity in edges[node].items():
                    if capacity and neighbor not in parent:
                        parent[neighbor] = node
                        queue.append(neighbor)
            if sink not in parent:
                return None
            flow = needed
            node = sink
            while node is not source:
                previous = parent[node]
                flow = min(flow, edges[previous][node])
                node = previous
            node = sink
            while node is not source:
                previous = parent[node]
                edges[previous][node] -= flow
                edges[node][previous] = edges[node].get(previous, 0) + flow
                node = previous
            needed -= flow
        allocation = [[] for _ in demands]
        for (slot, variant), (lower, _) in limits.items():
            used = lower + edges[slot].get(variant, 0)
            if used:
                allocation[slot].append((variant, used))
        return allocation

    def _tagged_auto_materials(self, recipe, items, times):
        materials = Counter()
        slots_by_variant = defaultdict(list)
        for slot, stack in sorted(items.items()):
            name = self.item_names.get(int(stack.id)) if stack.id else None
            if name is not None and 0 <= slot <= 255 and stack.stack_size > 0 and stack.net_id_variant:
                variant = name, int(stack.aux_value)
                slots_by_variant[variant].append(slot)
                materials[variant] += int(stack.stack_size)
        for ingredient in recipe.ingredients:
            if ingredient.tag is not None and not self._tag_members.get(ingredient.tag):
                raise ValueError(f"unknown recipe tag {ingredient.tag!r}")
        # The request has a single description for each recipe position. Plan
        # one craft using the number of complete rounds each variant can cover.
        per_craft = Counter({variant: amount // times for variant, amount in materials.items() if amount >= times})
        allocation = self._allocate_materials(recipe, per_craft, 1, whole_positions=False)
        if allocation is None:
            raise ValueError(f"not enough compatible ingredients for {times} crafts of {recipe.recipe_id}")
        return tuple((variant, slots_by_variant[variant]) for ((variant, _),) in allocation)

    async def wait_loaded(self, *, timeout: float = 15) -> tuple[Recipe, ...]:
        async with asyncio.timeout(timeout):
            await self._loaded.wait()
        return self.snapshot()


    def _select_auto_ingredients(self, recipe, items, times, cereal, slot_info, *, tagged):
        remaining = {slot: int(item.stack_size) for slot, item in items.items()}
        consumes_by_ingredient = [[] for _ in recipe.ingredients]
        ingredients = [None] * len(recipe.ingredients)

        if tagged:
            materials = self._tagged_auto_materials(recipe, items, times)
        else:
            materials = tuple(((i._item_name, _ANY_AUX_VALUE if i.aux_value is None else i.aux_value), items)
                              for i in recipe.ingredients)

        # Reserve exact variants before a wildcard can take them. The packet
        # still describes and consumes ingredients in the advertised order.
        for pos in sorted(range(len(materials)), key=lambda i: materials[i][0][1] == _ANY_AUX_VALUE):
            ingredient = recipe.ingredients[pos]
            (name, aux), slots = materials[pos]
            if name is None:
                raise ValueError("automatic crafting requires a known ingredient descriptor")
            ingredients[pos] = cereal.RecipeIngredientData(
                item_descriptor=cereal.ItemNameDescriptorData(full_name=name, aux_value=aux),
                stack_size=ingredient.count,
            )
            needed = ingredient.count * times
            for slot in slots:
                if needed <= 0:
                    break
                item = items[slot]
                if (not 0 <= slot <= 255 or remaining[slot] <= 0
                        or self.item_names.get(int(item.id)) != name
                        or aux not in (_ANY_AUX_VALUE, int(item.aux_value))):
                    continue
                used = min(needed, remaining[slot])
                consumes_by_ingredient[pos].append(cereal.ConsumeActionData(
                    amount=used,
                    source=slot_info(
                        "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                        slot, int(item.net_id_variant or 0),
                    ),
                ))
                remaining[slot] -= used
                needed -= used
            if needed:
                raise ValueError(f"not enough {name} to craft {recipe.recipe_id}")

        consumes = [action for group in consumes_by_ingredient for action in group]
        return ingredients, consumes

    async def craft_auto(
        self, recipe_id: str | int, destination_slot: int, *,
        additional_destination_slots: tuple[int, ...] = (),
        times: int = 1, timeout: float = 15, _queued: bool = False,
    ):
        """Craft from observed player inventory and return the matching BDS item-stack verdict.

        Send the CraftRecipeAuto/CraftResults/Consume/Place sequence.
        Update inventory only from response slots.
        BDS 1.26.52 requires an open player inventory window for this action.
        Each recipe position uses one concrete variant for a tagged recipe.
        Multiple results use one confirmed empty main inventory slot per result.
        """
        recipe = self.get(recipe_id)
        if recipe is None:
            raise KeyError(f"the server sent no recipe {recipe_id!r}")
        if self.inventory is None:
            raise RuntimeError("crafting requires player inventory")
        if not 0 <= destination_slot <= 255:
            raise ValueError("destination slot must fit in a byte")
        if not 1 <= times <= 255:
            raise ValueError("craft count must be between 1 and 255")
        if not recipe.results or not recipe.ingredients:
            raise ValueError("automatic crafting requires ingredients and one result stack")
        destination_slots = (destination_slot, *additional_destination_slots)
        if len(recipe.results) != len(destination_slots):
            raise ValueError("automatic crafting requires one destination slot per recipe result")
        multiple = len(destination_slots) > 1
        if any(not 1 <= output.count * times <= 255 for output in recipe.results):
            raise ValueError("result stack count must fit in a byte")

        protocol = self.packets.protocol
        window = None if self.containers is None else self.containers.window
        if multiple:
            if protocol.number != 2225 or times != 1 or window is None or window.container_type != "INVENTORY":
                raise ValueError("multiple automatic results require protocol 2225 and one craft in an open inventory screen")
            if not _fits_crafting_grid(recipe, 2):
                raise ValueError("the announced recipe does not fit the personal crafting grid")
            _validate_multi_result_slots(recipe, destination_slots)
            self._require_empty_personal_grid(window)

        b = protocol.binding
        cereal = b.ItemStackRequestCereal
        inventory = self.inventory
        carried = inventory.slots
        observed = {slot: item for slot, item in carried.items() if self._material_slot_is_observed(slot)}
        if multiple:
            destinations = _empty_result_destinations(carried, destination_slots)
            if any(inventory._known_main_transfer_slot(slot) is None for slot in destinations):
                raise ValueError("result destinations must be confirmed empty")
            observed = {slot: item for slot, item in observed.items() if 0 <= slot < _MAIN_INVENTORY_SIZE
                        and inventory._known_main_transfer_slot(slot) is not None}
        else:
            destinations = {destination_slot: inventory.item_or_empty(destination_slot)}
        items = {slot: item for slot, item in observed.items()
                 if inventory._can_plan_main_slot_write(slot, exclusive_only=not multiple)}

        def slot_info(name, slot, net_id):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ),
                slot=slot, net_id_variant=net_id,
            )

        tagged = any(ingredient.tag is not None for ingredient in recipe.ingredients)
        try:
            ingredients, consumes = self._select_auto_ingredients(recipe, items, times, cereal, slot_info, tagged=tagged)
        except ValueError as unavailable:
            if len(items) == len(observed):
                raise
            # A complete observed recipe can be temporarily blocked by an exchange.
            try:
                self._select_auto_ingredients(recipe, observed, times, cereal, slot_info, tagged=tagged)
            except ValueError:
                raise unavailable from None
            raise _InventoryMoveNotSubmitted("unconfirmed") from None

        request_id = inventory._allocate_request_id()
        output_descriptors, results, placements = _craft_result_actions(b, recipe, times, destinations, request_id, slot_info)
        actions = [
            cereal.CraftRecipeAutoActionData(
                recipe_net_id=recipe.net_id, num_crafts=times,
                ingredients=ingredients,
            ),
            results,
            *consumes,
            *placements,
        ]
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=actions, strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        if multiple:
            return await self._submit_auto_multiple(recipe, window, request, carried, consumes, output_descriptors,
                                                    timeout=timeout, queued=_queued)

        output_descriptor = output_descriptors[destination_slot]
        touched = {int(action.source.slot) for action in consumes}
        touched.add(destination_slot)
        planned_slots = {slot: _stack_snapshot(carried.get(slot)) for slot in touched} if tagged else None
        result_stack = _stack_snapshot(output_descriptor) if tagged else None

        def before_send():
            if self.containers is not None and self.containers.window is not window:
                raise RuntimeError("the crafting window changed before submission")
            if self.get(recipe_id) is not recipe:
                raise RuntimeError("the recipe changed before submission")
            current = inventory.slots
            if any(_stack_snapshot(current.get(slot)) != planned for slot, planned in planned_slots.items()):
                raise RuntimeError("the crafting inventory changed before submission")

        def apply(response):
            current_slots = inventory.slots
            success = response.result.name == "SUCCESS"
            for container in response.containers or ():
                if container.full_container_name.name.name not in (
                    "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                    "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                ):
                    continue
                for slot in container.slots:
                    index = int(slot.slot)
                    if index not in touched:
                        continue
                    current = current_slots.get(index)
                    delivering = success and index == destination_slot
                    if planned_slots is not None:
                        planned = planned_slots[index]
                        observed = _stack_snapshot(current)
                        if observed != planned:
                            # A receipt with only an amount and net ID cannot
                            # identify a replacement for a submitted stack.
                            expected = result_stack if delivering else planned
                            if expected is None or observed is None or not observed.net_id or not slot.amount:
                                continue
                            normalized = replace(
                                observed, count=expected.count,
                                net_id=expected.net_id if delivering else observed.net_id,
                            )
                            if normalized == expected:
                                corrected = _correct_observed_item(b, current, slot)
                                if corrected is not None:
                                    inventory._set_slot(index, corrected)
                            continue
                    elif current is not carried.get(index):
                        inventory._set_slot(index, _correct_observed_item(b, current, slot))
                        continue
                    previous = current or inventory.item_or_empty(index)
                    fallback = previous
                    if delivering:
                        previous = output_descriptor
                        fallback = output_descriptor
                    inventory._set_slot(index, _response_item(b, previous, fallback, slot))

        endpoints = None
        at_write = None
        if self.containers is not None and self.containers._is_personal_inventory_window(window):
            # A personal automatic craft uses the grid even though its item actions address main inventory.
            endpoints = (inventory._request_player_endpoints(request)
                         | {_CraftingGridEndpoint(id(window), slot) for slot in _PERSONAL_GRID_SLOTS})

            def at_write():
                if self.containers.window is not window or self.containers._window_close_requested:
                    raise RuntimeError("the crafting window changed before submission")

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, queued=_queued, before_send=before_send if planned_slots is not None else None,
            _endpoints=endpoints, _at_write=at_write,
        )

    def _require_empty_personal_grid(self, window):
        if self._sync_grid_window() is not window or self.containers.movement._changing_dimension:
            raise RuntimeError("the crafting window changed before submission")
        if not self._has_observed_empty_personal_grid():
            raise RuntimeError("multiple automatic results require an observed empty personal crafting grid")

    async def _submit_auto_multiple(self, recipe, window, request, carried, consumes, outputs, *, timeout, queued):
        inventory = self.inventory
        binding = self.packets.protocol.binding
        request_id = int(request.client_request_id.raw_id)
        consumed = Counter()
        for action in consumes:
            consumed[int(action.source.slot)] += int(action.amount)
        touched = consumed.keys() | outputs.keys()
        expected = {slot: _stack_snapshot(carried[slot]) for slot in touched}
        # An automatic request reserves the grid but its actions mutate only main inventory.
        endpoints = frozenset({(None, slot) for slot in touched}
                              | {_CraftingGridEndpoint(id(window), slot) for slot in _PERSONAL_GRID_SLOTS})
        observed = set()
        changed = set()
        unconfirmed_grid = False

        def observe(endpoint, item):
            if isinstance(endpoint, _CraftingGridEndpoint):
                return
            _, slot = endpoint
            observed.add(slot)
            if _stack_snapshot(item) != expected[slot]:
                changed.add(slot)

        def unconfirmed():
            nonlocal unconfirmed_grid
            unconfirmed_grid = True
            for slot in touched - observed:
                self._apply_multi_craft_slot(slot, None)
            changed.update(touched)

        def at_write():
            self._require_empty_personal_grid(window)
            if self.get(recipe.recipe_id) != recipe:
                raise RuntimeError("the crafting recipe changed before submission")
            owner = inventory._pending_requests[request_id]
            if inventory._has_submitted_request(endpoints, except_request=owner):
                raise RuntimeError("the crafting grid or inventory has a pending item-stack request")
            if any(_stack_snapshot(inventory._known_main_transfer_slot(slot)) != stack
                   for slot, stack in expected.items()):
                raise RuntimeError("crafting materials or destinations changed before submission")
            self._uncertain_empty_grid_slots.update(_PERSONAL_GRID_SLOTS)

        def apply(reply):
            if reply.result.name == "SUCCESS":
                for slot, amount in consumed.items():
                    if slot in changed or not self._material_slot_is_observed(slot):
                        continue
                    row = _exchange_receipt(reply, _PLAYER_CONTAINERS, slot)
                    remaining = expected[slot].count - amount
                    item = (_correct_observed_item(binding, carried[slot], row)
                            if row is not None and row.amount == remaining else None)
                    self._apply_multi_craft_slot(slot, item)
                catalog_current = self.get(recipe.recipe_id) == recipe
                for slot, output in outputs.items():
                    if slot not in changed and self._material_slot_is_observed(slot):
                        row = _exchange_receipt(reply, _PLAYER_CONTAINERS, slot) if catalog_current else None
                        self._apply_multi_craft_result(slot, carried[slot], output, row)
            if not unconfirmed_grid and self._sync_grid_window() is window:
                self._uncertain_empty_grid_slots.difference_update(_PERSONAL_GRID_SLOTS)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, queued=queued, _endpoints=endpoints,
            _at_write=at_write, _exclusive_exchange=True, _on_unconfirmed=unconfirmed, _on_slot_observed=observe,
        )

    def _apply_multi_craft_slot(self, slot, item):
        if item is None:
            self.inventory._count_observation_gaps.add(slot)
        self.inventory._set_slot(slot, item)

    def _apply_multi_craft_result(self, slot, previous, output, row):
        net_id = None if row is None else row.item_stack_net_id
        item = (_response_item(self.packets.protocol.binding, previous, output, row)
                if row is not None and row.amount == output.stack_size and net_id is not None and net_id.raw_id > 0
                else None)
        self._apply_multi_craft_slot(slot, item)

    async def stage_grid(self, source_slot: int, grid_slot: int, amount: int = 1, *,
                         timeout: float = 15, _queued: bool = False, expected_window=None):
        """Place an observed inventory item into the active 2x2 or workbench 3x3 grid.

        Return the matching BDS ItemStackResponse. Grid state comes from the
        player UI packets or the server's corrected request slots.
        """
        return await self._transfer_grid(source_slot, grid_slot, amount, into_grid=True,
                                         timeout=timeout, queued=_queued, expected_window=expected_window)

    async def return_grid(self, grid_slot: int, destination_slot: int, amount: int = 1, *,
                          timeout: float = 15, _queued: bool = False, expected_window=None):
        """Return observed material from the active crafting grid to the player inventory."""
        return await self._transfer_grid(destination_slot, grid_slot, amount, into_grid=False,
                                         timeout=timeout, queued=_queued, expected_window=expected_window)

    def _require_expected_workbench(self, window, expected_window):
        if expected_window is None:
            return
        if window is not expected_window:
            raise RuntimeError("the crafting window changed before submission")
        if not self.containers._is_workbench_window(window):
            raise ValueError("expected_window requires an observed supported workbench")
        self.containers._require_workbench_input_anchor()

    async def _transfer_grid(self, player_slot, grid_slot, amount, *, into_grid, timeout, queued,
                             expected_window=None):
        window = self._sync_grid_window()
        self._require_expected_workbench(window, expected_window)
        if not into_grid and (window is None or window.container_type not in ("INVENTORY", "WORKBENCH")):
            raise RuntimeError("open the inventory screen or a workbench before returning crafting inputs")
        if window is None:
            raise RuntimeError("open the inventory screen before staging crafting inputs")
        inventory = self.inventory
        if inventory is None:
            raise RuntimeError("crafting requires player inventory")
        workbench = window.container_type == "WORKBENCH"
        personal = window.container_type == "INVENTORY"
        grid_slots = _WORKBENCH_GRID_SLOTS if workbench else _PERSONAL_GRID_SLOTS
        checked = (personal or workbench) and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions")
        checked_workbench = workbench and checked
        if grid_slot not in grid_slots:
            raise ValueError(f"active crafting grid slots are {grid_slots.start} through {grid_slots.stop - 1}")
        if not 0 <= player_slot <= 255:
            raise ValueError("player slot must fit in a byte")
        if not 1 <= amount <= 255:
            raise ValueError("amount must be between 1 and 255")
        original_player = inventory.slots.get(player_slot)
        original_grid = self._grid_slots.get(grid_slot)
        source = original_player if into_grid else original_grid
        if source is None or int(source.id) == 0:
            raise ValueError("source slot has no observed item")
        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(name, slot, net_id):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ), slot=slot, net_id_variant=net_id,
            )

        player_label = "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER"
        grid_label = "CRAFTING_INPUT_CONTAINER"
        player = slot_info(player_label, player_slot, int(original_player.net_id_variant or 0) if original_player else 0)
        grid = slot_info(grid_label, grid_slot, int(original_grid.net_id_variant or 0) if original_grid else 0)
        action = (cereal.PlaceActionData(amount=amount, source=player, destination=grid) if into_grid
                  else cereal.TakeActionData(amount=amount, source=grid, destination=player))
        request_id = inventory._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        grid_endpoint = _CraftingGridEndpoint(id(window), grid_slot, personal=personal)
        player_endpoint = (None, player_slot)
        expected_grid = {grid_slot: self._grid_state(grid_slot)}
        stages_into_observed_empty = personal and into_grid and _observed_empty(original_grid)
        mode = self._game_mode_generation
        generation = mode() if mode is not None else None
        failed = False
        player_observed = player_observed_outside_window = False
        player_before = _stack_snapshot(original_player)
        grid_before = _stack_snapshot(original_grid)

        def same_context():
            return (self._sync_grid_window() is window and not self.containers._window_close_requested
                    and (mode is None or mode() is generation))

        def observe(endpoint, item):
            nonlocal player_observed, player_observed_outside_window
            if endpoint == player_endpoint:
                player_observed = True
                player_observed_outside_window = _valid_transfer_stack(item) and not same_context()

        def still_unconfirmed(item, before):
            if item is None:
                return True
            return _observed_empty(item) if before is None else _stack_snapshot(item) == before

        def invalidate_unchanged():
            if inventory._request_stream_ended:
                return
            if same_context() and still_unconfirmed(self._grid_slots.get(grid_slot), grid_before):
                self._invalidate_grid_slot(grid_slot)
            if (not player_observed_outside_window
                    and still_unconfirmed(inventory.slots.get(player_slot), player_before)):
                inventory._unconfirmed_swap_slots.add(player_endpoint)

        def on_failed_submission():
            nonlocal failed
            failed = True
            invalidate_unchanged()

        def checked_correction(previous, material, row, *, receive):
            if row is None or not _valid_transfer_stack(material):
                return None
            count = 0 if previous is None else int(previous.stack_size)
            moved = int(row.amount) - count if receive else count - int(row.amount)
            if not 0 < moved <= min(amount, int(material.stack_size)):
                return None
            if not receive:
                return _response_item(b, previous, previous, row)
            if previous is not None and previous.id:
                return _correct_observed_item(b, previous, row)
            if moved < material.stack_size and row.item_stack_net_id.raw_id == material.net_id_variant:
                # A split cannot give the destination the ID still held by the source.
                return None
            return _response_item(b, previous or inventory.item_or_empty(-1), material, row)

        def apply_checked(reply, grid_is_current):
            grid_row = _exchange_receipt(reply, (grid_label,), grid_slot)
            player_row = _exchange_receipt(reply, _PLAYER_CONTAINERS, player_slot)
            player_current = inventory.slots.get(player_slot)
            preserve_player = player_observed and (not same_context() or _stack_snapshot(player_current) != player_before)
            if reply.result.name == "SUCCESS":
                material = original_player if into_grid else original_grid
                grid_item = checked_correction(original_grid, material, grid_row, receive=into_grid)
                player_item = checked_correction(original_player, material, player_row, receive=not into_grid)
                if grid_is_current and grid_item is not None and player_item is not None:
                    before_count = (0 if grid_before is None else grid_before.count) + (
                        0 if player_before is None else player_before.count
                    )
                    same_id = grid_item.id and player_item.id and grid_item.net_id_variant == player_item.net_id_variant
                    if grid_item.stack_size + player_item.stack_size != before_count or same_id:
                        grid_item = player_item = None
                if grid_is_current and grid_item is None:
                    self._invalidate_grid_slot(grid_slot)
                if not preserve_player and player_item is None and still_unconfirmed(player_current, player_before):
                    inventory._unconfirmed_swap_slots.add(player_endpoint)
            else:
                grid_item = (None if grid_row is None else _correct_observed_item(b, original_grid, grid_row))
                player_item = (None if player_row is None else _correct_observed_item(b, original_player, player_row))

            if grid_is_current and grid_item is not None:
                self._set_grid_slot(grid_slot, grid_item)
            if not preserve_player and player_item is not None:
                if player_current is not original_player:
                    player_item = _correct_observed_item(b, player_current, player_row)
                if player_item is not None:
                    inventory._set_slot(player_slot, player_item)

        def apply(reply):
            if failed:
                # An ambiguous submission can refute an old report without supplying a fresh descriptor.
                if reply.result.name != "SUCCESS":
                    return
                groups = reply.containers or ()
                if len(groups) != 2 or any(len(group.slots) != 1 for group in groups):
                    return
                grid_row = _exchange_receipt(reply, (grid_label,), grid_slot)
                player_row = _exchange_receipt(reply, _PLAYER_CONTAINERS, player_slot)
                if grid_row is not None and player_row is not None:
                    grid_delta = grid_row.amount - (grid_before.count if grid_before is not None else 0)
                    player_delta = player_row.amount - (player_before.count if player_before is not None else 0)
                    moved = grid_delta if into_grid else player_delta
                    if grid_delta + player_delta == 0 and 0 < moved <= amount:
                        invalidate_unchanged()
                return
            grid_is_current = self._grid_state_is_current(window, grid_slot, expected_grid[grid_slot])
            if checked:
                apply_checked(reply, grid_is_current and same_context())
                return
            check_empty_proof = (grid_is_current and stages_into_observed_empty
                                 and grid_slot in self._uncertain_empty_grid_slots)

            def correct(current, slot):
                previous = current or inventory.item_or_empty(-1)
                fallback = source if reply.result.name == "SUCCESS" else previous
                if int(slot.amount) > 0 and int(previous.id) == int(fallback.id) == 0:
                    return None
                return _response_item(b, previous, fallback, slot)

            for container in reply.containers or ():
                name = container.full_container_name.name.name
                for slot in container.slots:
                    index = int(slot.slot)
                    if name in ("HOTBAR_CONTAINER", "INVENTORY_CONTAINER", player_label) and index == player_slot:
                        current = inventory.slots.get(index)
                        item = (correct(current, slot) if current is original_player
                                else _correct_observed_item(b, current, slot))
                        inventory._set_slot(index, item)
                    elif name == grid_label and index == grid_slot and grid_is_current:
                        current = self._grid_slots.get(index)
                        self._set_grid_slot(index, correct(current, slot))
            if check_empty_proof:
                row = _exchange_receipt(reply, (grid_label,), grid_slot)
                if row is None or (reply.result.name == "SUCCESS" and not row.amount):
                    self._uncertain_empty_grid_slots.add(grid_slot)

        def check_return_window():
            if self.containers.window is not window:
                raise RuntimeError("the crafting window changed before returning ingredients")

        checked_return = not into_grid and (checked or not queued)
        expected = (grid_before, player_before) if checked_return else None
        return_slots_changed = "crafting transfer slots changed before returning ingredients"

        def at_write():
            nonlocal original_player, player_before
            if expected_window is not None:
                self._require_expected_workbench(self._sync_grid_window(), expected_window)
            if personal or checked_workbench:
                if checked and self.containers._window_close_requested:
                    raise RuntimeError("the crafting window is closing")
                if checked and mode is not None and mode() is not generation:
                    raise RuntimeError("the game mode changed before crafting transfer submission")
                self._require_grid_state(
                    window, expected_grid,
                    changed_message=return_slots_changed if checked_workbench and checked_return else None,
                )
                if (grid_slot in self._unconfirmed_grid_slots
                        or checked and original_grid is not None and not _valid_transfer_stack(original_grid)):
                    raise RuntimeError("unconfirmed crafting inputs require a new observation")
            if personal:
                self._require_no_grid_destroy((grid_endpoint,))
            if checked and into_grid:
                current = inventory._known_main_transfer_slot(player_slot)
                snapshot = _stack_snapshot(current)
                if (snapshot is None or player_before is None
                        or replace(snapshot, count=player_before.count) != player_before):
                    raise RuntimeError("the crafting source changed before submission")
                original_player, player_before = current, snapshot
            if stages_into_observed_empty:
                self._uncertain_empty_grid_slots.add(grid_slot)
            if not checked_return:
                return
            check_return_window()
            grid_item = self._grid_slots.get(grid_slot)
            player_item = inventory.slots.get(player_slot)
            if (_stack_snapshot(grid_item), _stack_snapshot(player_item)) != expected:
                raise RuntimeError(return_slots_changed)
            if checked and player_item is not None and inventory._known_main_transfer_slot(player_slot) is None:
                raise RuntimeError("unconfirmed player slot requires a new observation")
            owner = inventory._pending_requests[request_id]
            if any(pending is not owner for pending in inventory._requests_for_endpoints((player_endpoint,))):
                raise RuntimeError("the player slot has a pending item-stack request")
            original_player = player_item
            player_before = _stack_snapshot(player_item)

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, queued=queued,
            before_send=check_return_window if not (personal or checked_workbench or into_grid) and queued else None,
            _at_write=at_write if personal or checked_workbench or checked_return else None,
            _endpoints=frozenset((player_endpoint, grid_endpoint)),
            _on_slot_observed=observe if checked else None,
            _on_failed_submission=on_failed_submission if checked else None,
        )

    async def craft_grid(self, recipe_id: str | int, destination_slot: int, *,
                         additional_destination_slots: tuple[int, ...] = (),
                         times: int = 1, timeout: float = 15, _queued: bool = False, expected_window=None):
        """Craft from the observed 2x2 or workbench 3x3 grid; return BDS's response.

        The server decides whether the staged layout matches the chosen recipe.
        """
        recipe = self.get(recipe_id)
        if recipe is None:
            raise KeyError(f"the server sent no recipe {recipe_id!r}")
        window = self._sync_grid_window()
        self._require_expected_workbench(window, expected_window)
        inventory = self.inventory
        if inventory is None or window is None:
            raise RuntimeError("open the inventory screen before grid crafting")
        if not 0 <= destination_slot <= 255:
            raise ValueError("destination slot must fit in a byte")
        if not 1 <= times <= 255:
            raise ValueError("craft count must be between 1 and 255")
        destination_slots = (destination_slot, *additional_destination_slots)
        if len(recipe.results) != len(destination_slots):
            raise ValueError("grid crafting requires one destination slot per recipe result")
        multiple = len(destination_slots) > 1
        if multiple:
            if self.packets.protocol.number == 2259:
                raise ValueError("multiple grid results have not been verified on protocol 2259")
            if window.container_type not in ("INVENTORY", "WORKBENCH") or times != 1:
                raise ValueError("multiple results require one craft in an open inventory screen or workbench")
            _validate_multi_result_slots(recipe, destination_slots)
        if any(not 1 <= output.count * times <= 255 for output in recipe.results):
            raise ValueError("result stack count must fit in a byte")
        grid_slots = _WORKBENCH_GRID_SLOTS if window.container_type == "WORKBENCH" else _PERSONAL_GRID_SLOTS
        if not self._unconfirmed_grid_slots.isdisjoint(grid_slots):
            raise RuntimeError("unconfirmed crafting inputs require a new observation")

        def observed_grid():
            return {slot: item for slot, item in self._grid_slots.items()
                    if slot in grid_slots and int(item.id) != 0}

        grid = observed_grid()
        if not grid:
            raise ValueError("no observed crafting ingredients in the active grid")
        carried = inventory.slots
        if multiple:
            observed_destinations = _empty_result_destinations(carried, destination_slots)
            if any(not item.net_id_variant or item.net_id_variant < 0 for item in grid.values()):
                raise ValueError("crafting inputs must have observed stack IDs")
            destinations = observed_destinations
        else:
            observed_destinations = {destination_slot: carried.get(destination_slot)}
            destinations = {destination_slot: inventory.item_or_empty(destination_slot)}
        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(name, slot, net_id):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ), slot=slot, net_id_variant=net_id,
            )

        request_id = inventory._allocate_request_id()
        output_descriptors, results, placements = _craft_result_actions(b, recipe, times, destinations, request_id, slot_info)
        actions = [
            cereal.CraftRecipeActionData(recipe_net_id=recipe.net_id, num_crafts=times),
            results,
            *[
                cereal.ConsumeActionData(
                    amount=times,
                    source=slot_info("CRAFTING_INPUT_CONTAINER", slot,
                                     int(item.net_id_variant or 0)),
                )
                for slot, item in sorted(grid.items())
            ],
            *placements,
        ]
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=actions, strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        submitted_destination = observed_destinations[destination_slot]
        destination_observed = False

        def observe_destination(endpoint, _):
            nonlocal destination_observed
            if endpoint == (None, destination_slot):
                destination_observed = True

        def apply(reply):
            current_inputs = {slot for slot, expected in expected_grid.items()
                              if self._grid_state_is_current(window, slot, expected)}
            for container in reply.containers or ():
                if container.full_container_name.name.name != "CRAFTING_INPUT_CONTAINER":
                    continue
                for slot in container.slots:
                    index = int(slot.slot)
                    if index in current_inputs:
                        source = grid[index]
                        self._set_grid_slot(index, _response_item(b, source, source, slot))

            current = inventory.slots.get(destination_slot)
            # The verdict cannot replace a direct observation made after submission.
            if destination_observed or current is not submitted_destination:
                return
            row = _exchange_receipt(reply, _PLAYER_CONTAINERS, destination_slot)
            if row is None:
                return
            if reply.result.name != "SUCCESS":
                corrected = _correct_observed_item(b, current, row)
                if corrected is not None:
                    inventory._set_slot(destination_slot, corrected)
                return
            previous = destinations[destination_slot]
            output = output_descriptors[destination_slot]
            if row.amount != previous.stack_size + output.stack_size:
                return
            if previous.id:
                # When stacking, the receipt must identify that same stack.
                if (row.item_stack_net_id.raw_id != previous.net_id_variant
                        or replace(_stack_snapshot(previous), count=output.stack_size, net_id=None)
                        != _stack_snapshot(output)):
                    return
            inventory._set_slot(destination_slot, _response_item(b, previous, output, row))

        personal = window.container_type == "INVENTORY"
        workbench = (window.container_type == "WORKBENCH"
                     and _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"))
        grid_endpoints = {_CraftingGridEndpoint(id(window), slot, personal=personal) for slot in grid}
        reserved_grid = grid_endpoints
        if personal or workbench:
            reserved_grid = grid_endpoints | {_CraftingGridEndpoint(id(window), slot) for slot in grid_slots if slot not in grid}
        player_endpoints = {(None, slot) for slot in destination_slots}
        expected_grid = {slot: self._grid_state(slot) for slot in grid}

        def check_personal_grid_write():
            self._require_grid_state(window, expected_grid)
            if not self._unconfirmed_grid_slots.isdisjoint(grid_slots):
                raise RuntimeError("unconfirmed crafting inputs require a new observation")
            if observed_grid().keys() != grid.keys():
                raise RuntimeError("crafting inputs changed before submission")
            self._require_no_grid_destroy(grid_endpoints)

        def check_workbench_grid_write():
            nonlocal submitted_destination
            if expected_window is not None:
                self._require_expected_workbench(self._sync_grid_window(), expected_window)
            check_personal_grid_write()
            if self.containers._window_close_requested:
                raise RuntimeError("the crafting window is closing")
            if self.get(recipe_id) != recipe:
                raise RuntimeError("the crafting recipe changed before submission")
            current = inventory.slots.get(destination_slot)
            if _stack_snapshot(current) != _stack_snapshot(submitted_destination):
                raise RuntimeError("the crafting destination changed before submission")
            submitted_destination = current

        if not multiple:
            return await inventory._request_item_stack(
                request, apply, timeout=timeout, queued=_queued,
                _endpoints=frozenset(player_endpoints | reserved_grid), _on_slot_observed=observe_destination,
                _at_write=(check_workbench_grid_write if workbench
                           else check_personal_grid_write if personal else None),
            )

        expected_destinations = {slot: _stack_snapshot(item) for slot, item in observed_destinations.items()}
        # A second multi-result request cannot use this grid until the first receives its verdict.
        protected_endpoints = player_endpoints | {(id(window), -1)}
        submitted_grid_versions = {}
        changed_destinations = set()

        def observe_destination(change):
            if change.slot in expected_destinations:
                changed_destinations.add(change.slot)

        def at_write():
            if expected_window is not None:
                self._require_expected_workbench(self._sync_grid_window(), expected_window)
            if self._sync_grid_window() is not window:
                raise RuntimeError("the crafting window changed before submission")
            if self.get(recipe_id) != recipe:
                raise RuntimeError("the crafting recipe changed before submission")
            current_grid = {slot: _stack_snapshot(item) for slot, item in observed_grid().items()}
            if (not self._unconfirmed_grid_slots.isdisjoint(grid_slots)
                    or current_grid != {slot: snapshot for slot, (snapshot, _) in expected_grid.items()}):
                raise RuntimeError("crafting inputs changed before submission")
            if personal:
                check_personal_grid_write()
            carried = inventory.slots
            current_destinations = {slot: carried.get(slot) for slot in destination_slots}
            if ({slot: _stack_snapshot(item) for slot, item in current_destinations.items()} != expected_destinations
                    or any(inventory._main_transfer_slot_is_unconfirmed(slot) or slot in inventory._count_observation_gaps
                           for slot in destination_slots)):
                raise RuntimeError("crafting destinations are no longer confirmed empty")
            owner = inventory._pending_requests[request_id]
            if any(pending is not owner for pending in inventory._requests_for_endpoints(protected_endpoints)):
                raise RuntimeError("the crafting window or a result destination has a pending item-stack request")
            submitted_grid_versions.update((slot, self._grid_versions.get(slot, 0)) for slot in grid)
            unsubscribe = inventory.subscribe_inventory_changes(observe_destination)
            # A submitted request can still receive its verdict after the caller stops waiting.
            owner.reply.add_done_callback(lambda _: unsubscribe())

        def unique_receipt(rows):
            if rows and rows[0].slot == rows[0].requested_slot and all(row == rows[0] for row in rows[1:]):
                return rows[0]
            return None

        def apply_multiple(reply):
            if reply.result.name != "SUCCESS":
                return
            inputs, outputs = defaultdict(list), defaultdict(list)
            for group in reply.containers or ():
                name = group.full_container_name.name.name
                if name == "CRAFTING_INPUT_CONTAINER":
                    receipts = inputs
                elif name in _PLAYER_CONTAINERS:
                    receipts = outputs
                else:
                    continue
                for slot in group.slots:
                    receipts[int(slot.slot)].append(slot)
                    if slot.requested_slot != slot.slot:
                        receipts[int(slot.requested_slot)].append(slot)

            if self.containers.window is window:
                for index, version in submitted_grid_versions.items():
                    if self._grid_versions.get(index, 0) != version:
                        continue
                    row = unique_receipt(inputs.get(index))
                    current = self._grid_slots.get(index)
                    item = None if row is None else _correct_observed_item(b, current, row)
                    self._set_grid_slot(index, item)
                    if item is None:
                        self._unconfirmed_grid_slots.add(index)

            for index, output in output_descriptors.items():
                if index in changed_destinations:
                    continue
                row = unique_receipt(outputs.get(index))
                self._apply_multi_craft_result(index, destinations[index], output, row)

        return await inventory._request_item_stack(
            request, apply_multiple, timeout=timeout, queued=_queued,
            _endpoints=frozenset(protected_endpoints | reserved_grid), _at_write=at_write,
        )

    def _cursor_craft_consumes(self, recipe, grid, layout, width):
        if recipe.kind == "shaped_recipes":
            positions = [divmod(slot - layout.start, width) for slot in grid]
            top = min(row for row, _ in positions)
            left = min(column for _, column in positions)
            if top + recipe.height > width or left + recipe.width > width:
                return None
            ingredients = {}
            for index, ingredient in enumerate(recipe.shape):
                if ingredient is not None:
                    row, column = divmod(index, recipe.width)
                    ingredients[layout.start + (top + row) * width + left + column] = ingredient
            if ingredients.keys() != grid.keys():
                return None
            for slot, ingredient in ingredients.items():
                if not self._matches_ingredient(ingredient, grid[slot]):
                    return None
            return {slot: ingredient.count for slot, ingredient in ingredients.items()}

        if len(grid) != len(recipe.ingredients) or any(ingredient.count != 1 for ingredient in recipe.ingredients):
            return None
        # A shapeless ingredient occupies one distinct observed cell, even if
        # a cell holds a stack that could supply multiple ingredients by count.
        materials = {slot: (self.item_names.get(int(stack.id)), int(stack.aux_value)) for slot, stack in grid.items()}
        positions = Counter({(name, aux, slot): 1 for slot, (name, aux) in materials.items() if name is not None})
        if self._allocate_materials(recipe, positions, 1) is None:
            return None
        return dict.fromkeys(grid, 1)

    def _matches_ingredient(self, ingredient: RecipeIngredient, stack) -> bool:
        name = self.item_names.get(int(stack.id))
        names = (self._tag_members.get(ingredient.tag, ()) if ingredient.tag is not None
                 else (ingredient._item_name,))
        return (name is not None and name in names and ingredient.aux_value in (_ANY_AUX_VALUE, int(stack.aux_value))
                and stack.stack_size >= ingredient.count)

    async def craft_grid_to_cursor(self, recipe_id: str | int, *, timeout: float = 15):
        recipe = self.get(recipe_id)
        if recipe is None:
            raise KeyError(f"the server sent no recipe {recipe_id!r}")
        window = self._sync_grid_window()
        layout = self._grid_layout(window)
        inventory = self.inventory
        if layout is None or inventory is None or inventory._cursor_window is not window:
            raise RuntimeError("open a personal inventory screen or workbench before crafting to the cursor")
        personal = layout == _PERSONAL_GRID_SLOTS
        width = 2 if personal else 3
        if (len(recipe.results) != 1 or recipe.kind not in ("shaped_recipes", "shapeless_recipes")
                or not _fits_crafting_grid(recipe, width)):
            raise ValueError("crafting to the cursor requires a supported single-result recipe for the active grid")
        output, = recipe.results
        if not output.item_id or not output.name or not 1 <= output.count <= 255:
            raise ValueError("the crafting result requires a known item and valid count")
        cursor = inventory._cursor_item
        if not _valid_transfer_stack(cursor):
            raise ValueError("the cursor stack must be confirmed")
        cursor_before = _stack_snapshot(cursor)
        cursor_count = cursor_before.count + output.count
        capacity = None

        def current_capacity():
            name = self.item_names.get(cursor_before.item_id)
            return (vanilla_item_stack_limits(self.packets.protocol.number).get(name)
                    if name == output.name else None)

        if cursor_before.item_id:
            # Match the result's full item description independently of count and network ID.
            if cursor_before != replace(
                cursor_before, item_id=output.item_id, aux_value=output.aux_value,
                block_runtime_id=output.block_runtime_id & 0xFFFFFFFF, user_data_buffer=output.user_data_buffer,
            ):
                raise ValueError("the cursor stack is incompatible with the crafting result")
            capacity = current_capacity()
            if capacity is None:
                raise ValueError("crafting into an occupied cursor requires a known stack capacity")
            if cursor_count > capacity:
                raise ValueError("the cursor cannot hold the entire crafting result")
        grid = {slot: self._known_grid_slot(window, slot) for slot in layout}
        if not all(_valid_transfer_stack(item) for item in grid.values()):
            raise ValueError("all crafting grid slots must be confirmed")
        inputs = {slot: item for slot, item in grid.items() if item.id}
        if not inputs:
            raise ValueError("no observed crafting ingredients in the active grid")
        consumes = self._cursor_craft_consumes(recipe, inputs, layout, width)
        if consumes is None:
            raise ValueError("observed crafting ingredients do not match the recipe")
        stack_ids = [int(item.net_id_variant) for item in inputs.values()]
        if cursor_before.item_id:
            stack_ids.append(cursor_before.net_id)
        if len(set(stack_ids)) != len(stack_ids):
            raise ValueError("crafting slots must have distinct stack network IDs")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        request_id = inventory._allocate_request_id()

        def slot_info(name, slot, net_id):
            return cereal.SlotInfoData(full_container_name=b.FullContainerName(name=b.ContainerEnumName[name]),
                                       slot=slot, net_id_variant=net_id)

        output_descriptors, results, placements = _craft_result_actions(
            b, recipe, 1, {0: cursor}, request_id, slot_info, to_cursor=True,
        )
        grid_container = "CRAFTING_INPUT_CONTAINER"
        actions = [cereal.CraftRecipeActionData(recipe_net_id=recipe.net_id, num_crafts=1), results]
        actions.extend(cereal.ConsumeActionData(
            amount=amount, source=slot_info(grid_container, slot, int(inputs[slot].net_id_variant)),
        ) for slot, amount in sorted(consumes.items()))
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id), actions=actions + placements,
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        cursor_endpoint = (id(window), 0)
        grid_endpoints = {slot: _CraftingGridEndpoint(id(window), slot, personal=personal) for slot in layout}
        endpoints = frozenset((cursor_endpoint, *grid_endpoints.values()))
        originals = {cursor_endpoint: cursor_before}
        originals.update((grid_endpoints[slot], _stack_snapshot(item)) for slot, item in inputs.items())
        expected_grid = {slot: self._grid_state(slot) for slot in layout}
        newer = set()
        mode = self._game_mode_generation
        generation = None if mode is None else mode()

        def current_window():
            return (self._sync_grid_window() is window and inventory._cursor_window is window
                    and not self.containers._window_close_requested and (mode is None or mode() is generation))

        def at_write():
            if not current_window():
                raise RuntimeError("the crafting window or game mode changed before submission")
            self._require_grid_state(window, expected_grid)
            if any(self._known_grid_slot(window, slot) is None for slot in layout):
                raise RuntimeError("crafting inputs are no longer confirmed")
            if self.get(recipe_id) != recipe or self._cursor_craft_consumes(recipe, inputs, layout, width) != consumes:
                raise RuntimeError("the crafting recipe or item registry changed before submission")
            if _stack_snapshot(inventory._cursor_item) != cursor_before:
                raise RuntimeError("the observed cursor stack changed before submission")
            if cursor_before.item_id and current_capacity() != capacity:
                raise RuntimeError("the cursor stack capacity changed before submission")
            owner = inventory._pending_requests[request_id]
            if inventory._has_submitted_request(endpoints, except_request=owner):
                raise RuntimeError("the crafting grid or cursor has a pending item-stack request")
            inventory._cursor_item = None
            for slot in inputs:
                self._invalidate_grid_slot(slot)

        def observe(endpoint, item):
            if endpoint in originals and _stack_snapshot(item) != originals[endpoint]:
                newer.add(endpoint)

        def retire_repeated():
            if not current_window():
                return
            inventory._retire_repeated_cursor(window, originals[cursor_endpoint])
            for slot, item in inputs.items():
                if _stack_snapshot(self._grid_slots.get(slot)) == _stack_snapshot(item):
                    self._invalidate_grid_slot(slot)

        def apply(reply):
            if not current_window() or reply.result.name != "SUCCESS":
                return
            # A late verdict can disprove a repeated pre-request report. It
            # cannot replace a newer independent description or a new window.
            retire_repeated()
            for slot, amount in consumes.items():
                if grid_endpoints[slot] in newer:
                    continue
                row = _exchange_receipt(reply, (grid_container,), slot)
                item = inputs[slot]
                if row is not None and row.amount == item.stack_size - amount:
                    updated = _correct_observed_item(b, item, row)
                    if updated is not None:
                        self._set_grid_slot(slot, updated)

            row = _single_cursor_receipt(reply)
            if cursor_endpoint not in newer and row is not None and row.amount == cursor_count:
                inventory._cursor_item = (_correct_observed_item(b, cursor, row) if cursor_before.item_id else
                                          _response_item(b, cursor, output_descriptors[0], row))

        return await inventory._request_item_stack(
            request, apply, timeout=timeout, _endpoints=endpoints, _at_write=at_write, _exclusive_exchange=True,
            _on_slot_observed=observe, _on_failed_submission=retire_repeated,
        )

    def close(self) -> None:
        self._unsubscribe()
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
        self._on_reader_end(None)
        if self._qa_recipe_aliases is not None:
            self._qa_recipe_aliases.clear()
