"""Submit an ordinary survival placement and observe its world and inventory context."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from itertools import product
from math import ceil, floor, hypot, isclose, isfinite
from typing import Literal

from .block_raycast import _float32, trace_blocks_towards
from .blocks import FACE_OFFSETS, _BlockUseOutOfRange, BlockChange, BlockStateObservation, Blocks
from .containers import Containers
from .creative_inventory import CreativeInventory
from .entities import Entities, EntitySpawn
from .entity_registry import vanilla_entity_dimensions
from .inventory import HeldItemStack, InventorySlotChange, _MAIN_INVENTORY_SIZE, _stack_snapshot
from .item_registry import ItemRegistrySnapshot
from .movement import Movement
from .protocol import RawPacket


_PlacementReason = Literal[
    "observations_complete", "timed_out", "precondition_failed", "dimension_changed",
    "disconnected", "send_failed", "cancelled", "creative_observations_complete", "game_mode_changed",
]

_WATERCRAFT = {
    f"minecraft:{hull}_{prefix}{kind}": (actor_type, variant)
    for hull, kind, variant in (
        ("oak", "boat", 0),
        ("spruce", "boat", 1),
        ("birch", "boat", 2),
        ("jungle", "boat", 3),
        ("acacia", "boat", 4),
        ("dark_oak", "boat", 5),
        ("mangrove", "boat", 6),
        ("bamboo", "raft", 7),
        ("cherry", "boat", 8),
        ("pale_oak", "boat", 9),
        ("poplar", "boat", 10),
    )
    for prefix, actor_type in (("", "minecraft:boat"), ("chest_", "minecraft:chest_boat"))
}
_MINECARTS = frozenset({"minecraft:minecart", "minecraft:chest_minecart", "minecraft:hopper_minecart"})
_CREATIVE_NON_EGG_ITEMS_2225 = frozenset({
    "minecraft:armor_stand", "minecraft:end_crystal", *_WATERCRAFT, *_MINECARTS,
})
_SPAWN_EGGS = {
    "minecraft:cow_spawn_egg": "minecraft:cow",
    "minecraft:pig_spawn_egg": "minecraft:pig",
    "minecraft:zombie_spawn_egg": "minecraft:zombie",
    "minecraft:villager_spawn_egg": "minecraft:villager_v2",
}
# Verified ordinary spawns on dry stone and grass block tops in protocol 2225.
_STONE_OR_GRASS_TOP_SPAWN_EGGS_2225 = {
    "minecraft:armadillo_spawn_egg": "minecraft:armadillo",
    "minecraft:bogged_spawn_egg": "minecraft:bogged",
    "minecraft:breeze_spawn_egg": "minecraft:breeze",
    "minecraft:cat_spawn_egg": "minecraft:cat",
    "minecraft:cave_spider_spawn_egg": "minecraft:cave_spider",
    "minecraft:chicken_spawn_egg": "minecraft:chicken",
    "minecraft:copper_golem_spawn_egg": "minecraft:copper_golem",
    "minecraft:creeper_spawn_egg": "minecraft:creeper",
    "minecraft:donkey_spawn_egg": "minecraft:donkey",
    "minecraft:endermite_spawn_egg": "minecraft:endermite",
    "minecraft:evoker_spawn_egg": "minecraft:evocation_illager",
    "minecraft:fox_spawn_egg": "minecraft:fox",
    "minecraft:goat_spawn_egg": "minecraft:goat",
    "minecraft:hoglin_spawn_egg": "minecraft:hoglin",
    "minecraft:horse_spawn_egg": "minecraft:horse",
    "minecraft:husk_spawn_egg": "minecraft:husk",
    "minecraft:llama_spawn_egg": "minecraft:llama",
    "minecraft:mooshroom_spawn_egg": "minecraft:mooshroom",
    "minecraft:mule_spawn_egg": "minecraft:mule",
    "minecraft:ocelot_spawn_egg": "minecraft:ocelot",
    "minecraft:panda_spawn_egg": "minecraft:panda",
    "minecraft:parched_spawn_egg": "minecraft:parched",
    "minecraft:piglin_brute_spawn_egg": "minecraft:piglin_brute",
    "minecraft:piglin_spawn_egg": "minecraft:piglin",
    "minecraft:pillager_spawn_egg": "minecraft:pillager",
    "minecraft:polar_bear_spawn_egg": "minecraft:polar_bear",
    "minecraft:rabbit_spawn_egg": "minecraft:rabbit",
    "minecraft:sheep_spawn_egg": "minecraft:sheep",
    "minecraft:silverfish_spawn_egg": "minecraft:silverfish",
    "minecraft:skeleton_horse_spawn_egg": "minecraft:skeleton_horse",
    "minecraft:skeleton_spawn_egg": "minecraft:skeleton",
    "minecraft:sniffer_spawn_egg": "minecraft:sniffer",
    "minecraft:snow_golem_spawn_egg": "minecraft:snow_golem",
    "minecraft:spider_spawn_egg": "minecraft:spider",
    "minecraft:stray_spawn_egg": "minecraft:stray",
    "minecraft:trader_llama_spawn_egg": "minecraft:trader_llama",
    "minecraft:vindicator_spawn_egg": "minecraft:vindicator",
    "minecraft:witch_spawn_egg": "minecraft:witch",
    "minecraft:wolf_spawn_egg": "minecraft:wolf",
    "minecraft:zoglin_spawn_egg": "minecraft:zoglin",
    "minecraft:zombie_horse_spawn_egg": "minecraft:zombie_horse",
    "minecraft:zombie_pigman_spawn_egg": "minecraft:zombie_pigman",
    "minecraft:zombie_villager_spawn_egg": "minecraft:zombie_villager_v2",
}
_STONE_TOP_ONLY_SPAWN_EGGS_2225 = {
    "minecraft:allay_spawn_egg": "minecraft:allay",
    "minecraft:bat_spawn_egg": "minecraft:bat",
    "minecraft:bee_spawn_egg": "minecraft:bee",
    "minecraft:parrot_spawn_egg": "minecraft:parrot",
    "minecraft:wandering_trader_spawn_egg": "minecraft:wandering_trader",
}
# Each entry gives the actor and the horizontal reach of its box in cells
# from the stone top's center column. These actors span three vertical cells.
_TALL_STONE_TOP_SPAWN_EGGS_2225 = {
    "minecraft:camel_spawn_egg": ("minecraft:camel", 1),
    "minecraft:camel_husk_spawn_egg": ("minecraft:camel_husk", 1),
    "minecraft:creaking_spawn_egg": ("minecraft:creaking", 0),
    "minecraft:enderman_spawn_egg": ("minecraft:enderman", 0),
    "minecraft:iron_golem_spawn_egg": ("minecraft:iron_golem", 1),
    "minecraft:ravager_spawn_egg": ("minecraft:ravager", 1),
    "minecraft:wither_skeleton_spawn_egg": ("minecraft:wither_skeleton", 0),
}
_WIDE_EGGS_WITH_STONE_OFFSET_2225 = frozenset({"minecraft:camel", "minecraft:iron_golem", "minecraft:ravager"})
_FISH_STONE_TOP_SPAWN_EGGS_2225 = {
    "minecraft:cod_spawn_egg": "minecraft:cod",
    "minecraft:salmon_spawn_egg": "minecraft:salmon",
    "minecraft:tropical_fish_spawn_egg": "minecraft:tropicalfish",
}
_EGG_TOP_SURFACES = ("minecraft:stone", "minecraft:grass_block", "minecraft:dirt", "minecraft:oak_planks")
_SNIFFER_OFFSET_TOLERANCE = 0.00002


@dataclass(frozen=True, slots=True)
class PlacementInventoryChange:
    """A one-item decrease observed in the submitted hotbar slot."""

    before: HeldItemStack
    after: HeldItemStack


@dataclass(frozen=True, slots=True)
class PlacementResult:
    """Local submission state and independent observations from the server."""

    dimension_id: int
    target: tuple[int, int, int]
    slot: int
    submitted: bool | None
    reason: _PlacementReason
    world_change: BlockChange | None
    inventory_change: PlacementInventoryChange | None


@dataclass(frozen=True, slots=True)
class WaterBucketFillResult:
    """The click's submission state and independently observed water and inventory changes."""

    dimension_id: int
    position: tuple[int, int, int]
    source_slot: int
    submitted: bool | None
    reason: _PlacementReason
    world_change: BlockChange | None
    selected_slot_change: InventorySlotChange | None
    water_bucket_change: InventorySlotChange | None

    @property
    def water_bucket_slot(self) -> int | None:
        """The observed destination when a single slot can be identified."""
        return None if self.water_bucket_change is None else self.water_bucket_change.slot


@dataclass(frozen=True, slots=True)
class EntityPlacementResult:
    """Local submission and independent server observations for an entity placement click."""

    dimension_id: int
    position: tuple[int, int, int]
    slot: int
    submitted: bool | None
    reason: _PlacementReason
    spawn: EntitySpawn | None
    inventory_change: PlacementInventoryChange | None
    unchanged_stack_report: HeldItemStack | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class BoatPlacementResult(EntityPlacementResult):
    """Local submission and independent server observations for an oak boat click."""


class _PreconditionChanged(Exception):
    pass


def _item_identity(stack: HeldItemStack) -> tuple[int, int, int, bytes]:
    return stack.item_id, stack.aux_value, stack.block_runtime_id, stack.user_data_buffer


def _one_item_decrease(before: HeldItemStack, after: HeldItemStack | None) -> bool:
    return (after is not None and after.count == before.count - 1
            and (after.item_id == 0 if before.count == 1 else _item_identity(after) == _item_identity(before)))


def _is_water_source(state: BlockStateObservation | None) -> bool:
    if state is None or state.name != "minecraft:water":
        return False
    depth = state.properties.get("liquid_depth")
    return type(depth) is int and depth == 0


def _fish_egg_water_cells(
    blocks: Blocks, adjacent: tuple[int, int, int], head: tuple[int, int, int], *, allow_flow: bool,
) -> tuple[tuple[int, int, int], ...]:
    bottom = blocks.observed_block_state(adjacent)
    if _is_water_source(bottom):
        return (adjacent, head) if _is_water_source(blocks.observed_block_state(head)) else (adjacent,)
    if allow_flow and bottom is not None and bottom.name == "minecraft:water":
        depth = bottom.properties.get("liquid_depth")
        if type(depth) is int and depth == 1:
            return (adjacent,)
    return ()


def _is_minecart_rail(state: BlockStateObservation) -> bool:
    direction = state.properties.get("rail_direction")
    if type(direction) is not int:
        return False
    if state.name == "minecraft:rail":
        return 0 <= direction <= 9
    if (state.name not in ("minecraft:golden_rail", "minecraft:activator_rail", "minecraft:detector_rail")
        or not 0 <= direction <= 5):
        return False
    power = state.properties.get("rail_data_bit")
    if type(power) is not int:
        return False
    return power == 0 or (power == 1 and state.name != "minecraft:detector_rail")


def _dry_watercraft_spawn_offset(
    blocks: Blocks, position: tuple[int, int, int], origin: tuple[float, float, float] | None, item_name: str,
    *, allow_corner_slab: bool,
) -> tuple[float, float, float] | None:
    eye, _ = blocks.movement.raycast_pose
    if origin is None or eye != origin:
        return None
    x, y, z = position
    corner = (x + 1, y + 1, z + 1)
    corner_half = None
    if allow_corner_slab and item_name == "minecraft:oak_boat":
        state = blocks.observed_block_state(corner)
        if state is not None and state.name == "minecraft:smooth_stone_slab":
            half = state.properties.get("minecraft:vertical_half")
            if half in ("top", "bottom"):
                bottom = .5 if half == "top" else 0.
                if blocks.observed_block_collision_boxes(corner) == ((0, bottom, 0, 1, bottom + .5, 1),):
                    corner_half = half
    displaced = corner_half == "bottom"
    floor_names = ("minecraft:stone",) if corner_half is not None else ("minecraft:stone", "minecraft:packed_ice")
    for dx, dz in product(range(-1 if displaced else 0, 2), (0, 1)):
        floor = (x + dx, y, z + dz)
        above = (x + dx, y + 1, z + dz)
        support = blocks.observed_block_state(floor)
        if (support is None or support.name not in floor_names
            or blocks.observed_block_collision_boxes(floor) != ((0, 0, 0, 1, 1, 1),)):
            return None
        for cell, layer in ((floor, 1), (above, 0), (above, 1)):
            if cell == corner and layer == 0 and corner_half is not None:
                continue
            block = blocks.observed_block(cell, layer=layer)
            if block is None or block.is_air is not True:
                return None

    width, height = vanilla_entity_dimensions()[_WATERCRAFT[item_name][0]]
    # The physical hull starts at the support corner. The spawn packet's Y is higher than its feet.
    # A lower southeast slab shifts the oak hull west until its east edge touches the slab.
    # Check both hulls for other shapes since another obstruction could change the shift.
    min_x = 1 - width if displaced else 0
    for dx, dy, dz, layer in product(range(-2 if displaced else -1, 3), range(3), range(-1, 3), (0, 1)):
        boxes = blocks.observed_block_collision_boxes((x + dx, y + dy, z + dz), layer=layer)
        max_x = 1 if displaced and (dx, dy, dz, layer) == (1, 1, 1, 0) else width
        if boxes is None or any(
            dx + box[0] < max_x and dx + box[3] > min_x
            and dy + box[1] < 1 + height and dy + box[4] > 1
            and dz + box[2] < width and dz + box[5] > 0
            for box in boxes
        ):
            return None
    # The wire transaction encodes its origin as a Vec3. Rounding can cross the reach boundary.
    ox, oy, oz = origin
    from_pos = blocks.packets.protocol.binding.Vec3(x=ox, y=oy, z=oz)
    ray = trace_blocks_towards((from_pos.x, from_pos.y, from_pos.z), (x + .5, y + 1, z + .5),
                               dimension_id=blocks.dimension_id, max_distance=4.25, outline_at=blocks._outline_at)
    if (ray.status, ray.position, ray.face, ray.click_pos) != ("hit", position, 1, (.5, 1, .5)):
        return None
    return (1 - width / 2 if displaced else .7, 1.375, .7)


def _covered_sniffer_spawn(
    blocks: Blocks, position: tuple[int, int, int], origin: tuple[float, float, float] | None, movement: Movement,
) -> tuple[float, float, float] | None:
    state = movement.state
    grounding = movement._server_grounding
    # A position-only report can replace the origin without updating the ground flag.
    if (origin is None or movement.input_position != origin
        or grounding is None or grounding[1:3] != (True, origin) or state.feet_position is None
        or state.feet_position != movement.observed_feet_position or movement._entity_cursor_pose() is None
        or state.moving or state.sneaking or state.sprint_key_down or state.sprinting
        or movement._input_source is not None or movement._pose_intents
        or movement._teleport_pending is not None or movement._flight_start_tick is not None
        or movement._stationary_mining_pose() is None):
        return None

    x, y, z = position
    center_x, center_z = x + .5, z + .5
    # The stock spawn moves two blocks toward the standing player's minimum X/Z corner.
    dx, dz = _float32(origin[0]) - .3 - center_x, _float32(origin[2]) - .3 - center_z
    length = hypot(dx, dz)
    if not length:
        return None
    spawn_x, spawn_y, spawn_z = map(_float32, (center_x + 2 * dx / length, y + 1, center_z + 2 * dz / length))
    width, height = vanilla_entity_dimensions()["minecraft:sniffer"]
    # The entire box must stand over dry grass with dry air above.
    radius = _float32(width / 2) + _SNIFFER_OFFSET_TOLERANCE
    top = ceil(spawn_y + _float32(height) + _SNIFFER_OFFSET_TOLERANCE)
    for bx, bz in product(range(floor(spawn_x - radius), ceil(spawn_x + radius)),
                          range(floor(spawn_z - radius), ceil(spawn_z + radius))):
        support = blocks.observed_block_state((bx, y, bz))
        if support is None or support.name != "minecraft:grass_block":
            return None
        for by in range(y, top):
            cell = (bx, by, bz)
            if by > y:
                block = blocks.observed_block(cell)
                if block is None or block.is_air is not True:
                    return None
            extra = blocks.observed_block(cell, layer=1)
            if extra is None or extra.is_air is not True:
                return None
    return spawn_x, spawn_y, spawn_z


class _PlacementInputStopped(Exception):
    """The owned placement lane can no longer safely advance."""


async def _wait_for_placement[Result](
    submit: Coroutine[None, None, _PlacementReason | None],
    finished: asyncio.Future[_PlacementReason],
    timeout: float,
    result: Callable[[_PlacementReason], Result],
    *unsubscribe: Callable[[], None],
    advance: Callable[[], Awaitable[int]] | None = None,
) -> Result:
    sending = asyncio.create_task(submit)
    try:
        try:
            async with asyncio.timeout(timeout):
                await asyncio.wait((sending, finished), return_when=asyncio.FIRST_COMPLETED)
                if finished.done():
                    return result(finished.result())
                failure = sending.result()
                if failure is not None:
                    return result(failure)
                if advance is not None:
                    while not finished.done():
                        await asyncio.wait((finished,), timeout=0.05)
                        if not finished.done():
                            await advance()
                return result(await finished)
        except _PlacementInputStopped as error:
            return result(error.args[0])
        except TimeoutError:
            return result("timed_out")
        finally:
            for stop in unsubscribe:
                stop()
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
    except asyncio.CancelledError as error:
        error.placement_progress = result("cancelled")
        raise


async def observe_placement(
    containers: Containers,
    blocks: Blocks,
    creative: CreativeInventory,
    against: tuple[int, int, int],
    *,
    face: int,
    expected_runtime_id: int | None = None,
    expected_block_name: str | None = None,
    replace: bool = False,
    click_pos: tuple[float, float, float] | None = None,
    timeout: float = 15,
    _validate_click: Callable[[], bool] | None = None,
    _advance: Callable[[], Awaitable[int]] | None = None,
    _owned_click=None,
    _owned_advance=None,
) -> PlacementResult:
    """Send one click, then wait for both observations or an observation boundary."""
    if face not in FACE_OFFSETS:
        raise ValueError("placement face must be between 0 and 5")
    if (expected_runtime_id is None) == (expected_block_name is None):
        raise ValueError("specify exactly one of expected_runtime_id and expected_block_name")
    if expected_runtime_id is not None and (type(expected_runtime_id) is not int or not 0 <= expected_runtime_id < 2**32):
        raise ValueError("placement target requires an unsigned block runtime ID")
    if expected_block_name is not None and (
        not isinstance(expected_block_name, str) or not expected_block_name.startswith("minecraft:")
        or len(expected_block_name) == len("minecraft:")
    ):
        raise ValueError("placement target requires a fully qualified vanilla block name")
    if click_pos is not None and (len(click_pos) != 3 or not all(0 <= value <= 1 for value in click_pos)):
        raise ValueError("placement click point must have three block-local coordinates")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("placement timeout must be a finite nonnegative number")

    inventory, movement, packets = containers.inventory, containers.movement, containers.packets
    binding = packets.protocol.binding
    dx, dy, dz = FACE_OFFSETS[face]
    x, y, z = against
    target = (x, y, z) if replace else (x + dx, y + dy, z + dz)
    dimension = blocks.dimension_id
    held = inventory.held_item
    slot, before = held.slot, held.observed_item
    selection_revision = inventory.selection_revision
    clicked = blocks.observed_block(against)
    baseline = clicked if replace else blocks.observed_block(target)
    submitted = False
    world_change = None
    inventory_change = None
    inventory_baseline = None
    last_slot_descriptor = None
    observe_during_write = _validate_click is not None

    def result(reason: _PlacementReason) -> PlacementResult:
        return PlacementResult(dimension, target, slot, submitted, reason,
                               world_change if submitted is True else None,
                               inventory_change if submitted is True else None)

    if blocks._closed:
        return result("disconnected")
    if movement._changing_dimension:
        return result("dimension_changed")
    if (creative.game_mode != binding.GameType.SURVIVAL
        or before is None or before.item_id == 0 or before.count <= 0 or held.predicted_count is not None
        or clicked is None or clicked.is_air is not False or clicked.runtime_id is None
        or baseline is None or (not replace and baseline.is_air is not True)
        or (expected_runtime_id is not None and baseline.runtime_id == expected_runtime_id)):
        return result("precondition_failed")
    clicked_state = blocks._vanilla_state(clicked.runtime_id)
    is_short_grass = clicked_state is not None and clicked_state.name == "minecraft:short_grass"
    if replace != is_short_grass:
        return result("precondition_failed")
    if timeout == 0:
        return result("timed_out")

    finished = asyncio.get_running_loop().create_future()

    def finish(reason: _PlacementReason) -> None:
        if not finished.done():
            finished.set_result(reason)

    def receiving_receipts() -> bool:
        return submitted is True or (observe_during_write and submitted is None)

    def finish_if_observed() -> None:
        if submitted is True and world_change is not None and inventory_change is not None:
            finish("observations_complete")

    def matches_expected(runtime_id: int | None) -> bool:
        if expected_runtime_id is not None:
            return runtime_id == expected_runtime_id
        if runtime_id is None:
            return False
        state = blocks._vanilla_state(runtime_id)
        return state is not None and state.name == expected_block_name

    def on_block(change: BlockChange) -> None:
        nonlocal world_change
        if _owned_click is not None:
            active = packets._original_dispatch
            if active is None or packets._original_ingress(active[0]) is None:
                return
        if not receiving_receipts() or finished.done() or world_change is not None:
            return
        if replace:
            if change.before != baseline or change.after.is_air is not False:
                return
        elif change.before is None or change.before.is_air is not True or change.after.is_air is True:
            return
        if matches_expected(change.after.runtime_id):
            world_change = change
            finish_if_observed()

    inventory_packets = (binding.InventoryContentPacket.ID, binding.InventorySlotPacket.ID,
                         binding.InventoryTransactionPacket.ID, binding.ItemStackResponsePacket.ID)

    def on_packet(raw) -> None:
        nonlocal inventory_baseline, inventory_change, last_slot_descriptor
        if _owned_click is not None and packets._original_ingress(raw) is None:
            return
        if raw.packet_id == binding.ChangeDimensionPacket.ID:
            finish("dimension_changed")
        elif raw.packet_id == binding.DisconnectPacket.ID:
            finish("disconnected")
        elif (receiving_receipts() and not finished.done() and inventory_change is None
              and inventory_baseline is not None and raw.packet_id in inventory_packets):
            descriptor = inventory._slots.get(slot)
            # Inventory replaces the descriptor only when it applies a report for this slot.
            if descriptor is last_slot_descriptor:
                return
            last_slot_descriptor = descriptor
            after = inventory._observed_stack(slot)
            if _one_item_decrease(inventory_baseline, after):
                inventory_change = PlacementInventoryChange(inventory_baseline, after)
                finish_if_observed()
            elif observe_during_write and after != inventory_baseline:
                inventory_baseline = None

    def before_send() -> None:
        nonlocal submitted, inventory_baseline, last_slot_descriptor
        if movement._changing_dimension or blocks.dimension_id != dimension:
            finish("dimension_changed")
        if blocks._closed:
            finish("disconnected")
        current = inventory.held_item
        if (finished.done() or creative.game_mode != binding.GameType.SURVIVAL
            or inventory.selection_revision != selection_revision
            or current.slot != slot or current.observed_item != before or current.predicted_count is not None
            or blocks.observed_block(against) != clicked
            or (not replace and blocks.observed_block(target) != baseline)
            or (_validate_click is not None and not _validate_click())):
            raise _PreconditionChanged
        if observe_during_write:
            inventory_baseline = before
            last_slot_descriptor = inventory._slots.get(slot)
        submitted = None

    async def submit() -> _PlacementReason | None:
        nonlocal submitted, inventory_baseline, last_slot_descriptor
        if _owned_click is None:
            try:
                await movement.wait_for_position_sync(timeout=None)
            except ConnectionError:
                return "disconnected"
            if movement.input_position is None:
                return "precondition_failed"
        try:
            if _owned_click is None:
                await containers.click_block(against, blocks, face=face, click_pos=click_pos, _before_send=before_send)
            else:
                await _owned_click(before_send)
        except (_PreconditionChanged, _BlockUseOutOfRange):
            return "precondition_failed"
        except _PlacementInputStopped:
            raise
        except Exception:
            if submitted is False:
                raise
            return "send_failed"
        if not observe_during_write:
            last_slot_descriptor = inventory._slots.get(slot)
            observed = inventory._observed_stack(slot)
            if observed is not None and observed.count > 0 and _item_identity(observed) == _item_identity(before):
                inventory_baseline = observed
        submitted = True
        finish_if_observed()
        return None

    unsubscribe_block = blocks.subscribe_block_changes(on_block, dimension_id=dimension, position=target, layer=0)
    unsubscribe_packet = packets.subscribe_raw(on_packet)
    unsubscribe_end = packets.subscribe_reader_end(lambda _cause: finish("disconnected"))
    return await _wait_for_placement(
        submit(), finished, timeout, result, unsubscribe_block, unsubscribe_packet, unsubscribe_end,
        advance=_advance if _owned_advance is None else lambda: _owned_advance(finished.done),
    )


async def observe_water_bucket_fill(
    containers: Containers,
    blocks: Blocks,
    creative: CreativeInventory,
    get_item_registry: Callable[[], ItemRegistrySnapshot | None],
    position: tuple[int, int, int],
    *,
    timeout: float = 15,
) -> WaterBucketFillResult:
    """Click one main-layer source and observe its removal and the inventory exchange."""
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("water bucket fill timeout must be a finite nonnegative number")

    inventory, movement, packets = containers.inventory, containers.movement, containers.packets
    binding = packets.protocol.binding
    x, y, z = position
    position = (x, y, z)
    dimension = blocks.dimension_id
    slot = inventory.selected_slot
    selection_revision = inventory.selection_revision
    clicked = blocks.observed_block(position)
    submitted = False
    world_change = selected_change = None
    products: dict[int, InventorySlotChange] = {}

    def result(reason: _PlacementReason) -> WaterBucketFillResult:
        product = next(iter(products.values())) if len(products) == 1 else None
        return WaterBucketFillResult(dimension, position, slot, submitted, reason, world_change, selected_change, product)

    def name_for(stack: HeldItemStack) -> str | None:
        registry = get_item_registry()
        return None if registry is None or stack.item_id == 0 else registry.name_for_id(stack.item_id)

    def confirmed_stack(index: int) -> HeldItemStack | None:
        if (index in inventory._drop_key_counts or inventory._main_transfer_slot_is_unconfirmed(index)
                or inventory._requests_for_endpoints(((None, index),))):
            return None
        return inventory._observed_stack(index)

    def is_empty(stack: HeldItemStack | None) -> bool:
        return stack is not None and not (stack.item_id or stack.count or stack.net_id)

    def empty_destinations() -> set[int]:
        return {index for index in range(_MAIN_INVENTORY_SIZE) if index != slot and is_empty(confirmed_stack(index))}

    if blocks._closed or inventory._request_stream_ended or packets._reader_end_result()[0]:
        return result("disconnected")
    if movement._changing_dimension:
        return result("dimension_changed")
    before = confirmed_stack(slot)
    if (creative.game_mode != binding.GameType.SURVIVAL or before is None or before.count <= 0 or clicked is None
            or name_for(before) != "minecraft:bucket" or not _is_water_source(blocks._observed_2225_block_state(position))):
        return result("precondition_failed")
    stacked = before.count > 1
    if stacked and not empty_destinations():
        return result("precondition_failed")
    if timeout == 0:
        return result("timed_out")

    loop = asyncio.get_running_loop()
    finished = loop.create_future()
    empty_slots: set[int] = set()
    selected_baseline = None

    def finish(reason: _PlacementReason) -> None:
        if not finished.done():
            finished.set_result(reason)

    def complete_if_observed() -> None:
        if world_change is not None and selected_change is not None and len(products) == 1:
            finish("observations_complete")

    def on_block(change: BlockChange) -> None:
        nonlocal world_change
        if (submitted is True and not finished.done() and world_change is None
                and change.before == clicked and change.after.is_air is True):
            world_change = change
            loop.call_soon(complete_if_observed)

    def on_inventory(change: InventorySlotChange) -> None:
        nonlocal selected_change
        if submitted is not True or finished.done():
            return
        index, previous, after = change.slot, change.before, change.after
        if index != slot and index not in empty_slots:
            return
        if after is None or confirmed_stack(index) != after:
            empty_slots.discard(index)
            return
        water_bucket = after.count == 1 and name_for(after) == "minecraft:water_bucket"
        if index == slot:
            if (selected_change is not None or selected_baseline is None or previous is None
                    or previous.count != selected_baseline.count
                    or _item_identity(previous) != _item_identity(selected_baseline)):
                return
            exchanged = _one_item_decrease(previous, after) if stacked else water_bucket
            if exchanged:
                selected_change = change
                if not stacked:
                    products[index] = change
        elif not is_empty(after):
            empty_slots.remove(index)
            if water_bucket and is_empty(previous):
                products[index] = change
        # A complete inventory packet can publish several slot changes in one dispatch.
        loop.call_soon(complete_if_observed)

    def on_packet(raw: RawPacket) -> None:
        if raw.packet_id == binding.ChangeDimensionPacket.ID:
            finish("dimension_changed")
        elif raw.packet_id == binding.DisconnectPacket.ID:
            finish("disconnected")

    def before_send() -> None:
        nonlocal submitted, empty_slots
        if movement._changing_dimension or blocks.dimension_id != dimension:
            finish("dimension_changed")
        if blocks._closed:
            finish("disconnected")
        if (finished.done() or creative.game_mode != binding.GameType.SURVIVAL
                or inventory.selection_revision != selection_revision or confirmed_stack(slot) != before
                or name_for(before) != "minecraft:bucket" or blocks.observed_block(position) != clicked):
            raise _PreconditionChanged
        if stacked:
            empty_slots = empty_destinations()
            if not empty_slots:
                raise _PreconditionChanged
        submitted = None

    async def submit() -> _PlacementReason | None:
        nonlocal submitted, selected_baseline, empty_slots
        try:
            await movement.wait_for_position_sync(timeout=None)
        except ConnectionError:
            return "disconnected"
        if movement.input_position is None:
            return "precondition_failed"
        try:
            await containers.click_block(position, blocks, face=1, _before_send=before_send)
        except _PreconditionChanged:
            return "precondition_failed"
        except Exception:
            if submitted is False:
                raise
            return "send_failed"
        if confirmed_stack(slot) == before:
            selected_baseline = before
        empty_slots = {index for index in empty_slots if is_empty(confirmed_stack(index))}
        submitted = True
        return None

    unsubscribe_block = blocks.subscribe_block_changes(on_block, dimension_id=dimension, position=position, layer=0)
    unsubscribe_inventory = inventory.subscribe_inventory_changes(on_inventory)
    unsubscribe_packet = packets.subscribe_raw(on_packet)
    unsubscribe_end = packets.subscribe_reader_end(lambda _cause: finish("disconnected"))
    return await _wait_for_placement(
        submit(), finished, timeout, result, unsubscribe_block, unsubscribe_inventory, unsubscribe_packet,
        unsubscribe_end,
    )


async def observe_entity_placement[Result: EntityPlacementResult](
    containers: Containers,
    blocks: Blocks,
    creative: CreativeInventory,
    entities: Entities,
    get_item_registry: Callable[[], ItemRegistrySnapshot | None],
    position: tuple[int, int, int],
    *,
    result_type: type[Result],
    face: int = 1,
    timeout: float = 15,
) -> Result:
    """Submit one supported face click and wait for entity and inventory observations."""
    if not isinstance(face, int) or isinstance(face, bool) or face not in FACE_OFFSETS:
        raise ValueError("placement face must be an integer between 0 and 5")
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("placement timeout must be a finite nonnegative number")

    inventory, movement, packets = containers.inventory, containers.movement, containers.packets
    binding = packets.protocol.binding
    x, y, z = position
    position = (x, y, z)
    dimension = blocks.dimension_id
    held = inventory.held_item
    slot, before = held.slot, held.observed_item
    selection_revision = inventory.selection_revision
    submitted = False
    covered_sniffer = False
    spawn = None
    inventory_change = None
    inventory_baseline = None
    unchanged_stack_report = None

    def result(reason: _PlacementReason) -> Result:
        return result_type(dimension, position, slot, submitted, reason,
                           spawn if submitted is True else None, inventory_change if submitted is True else None,
                           unchanged_stack_report=unchanged_stack_report)

    def registry_name(item_id: int) -> str | None:
        registry = get_item_registry()
        return None if registry is None else registry.name_for_id(item_id)

    def selected_stack_is_current() -> bool:
        return (inventory._known_main_transfer_slot(slot) is not None
                and inventory._main_slot_agrees_with_equipment(slot, before))

    if blocks._closed or packets._reader_end_result()[0]:
        return result("disconnected")
    if movement._changing_dimension:
        return result("dimension_changed")
    mode = creative.game_mode
    in_creative = mode == binding.GameType.CREATIVE
    if (mode not in (binding.GameType.SURVIVAL, binding.GameType.CREATIVE)
        or before is None or before.item_id == 0 or before.count <= 0 or held.predicted_count is not None):
        return result("precondition_failed")

    item_name = registry_name(before.item_id)
    legacy_oak_boat = result_type is BoatPlacementResult
    observe_during_write = not in_creative and not legacy_oak_boat
    if in_creative and (packets.protocol.number != 2225 or legacy_oak_boat or not selected_stack_is_current()):
        return result("precondition_failed")
    mode_generation = creative._game_mode_generation if in_creative else None
    egg_actor = _SPAWN_EGGS.get(item_name)
    egg_surfaces = _EGG_TOP_SURFACES if egg_actor is not None and face == 1 else ("minecraft:stone",)
    tall_egg_radius = None
    fish_actor = None
    if egg_actor is None and face == 1 and packets.protocol.number == 2225:
        if tall_egg := _TALL_STONE_TOP_SPAWN_EGGS_2225.get(item_name):
            egg_actor, tall_egg_radius = tall_egg
        elif egg_actor := _STONE_OR_GRASS_TOP_SPAWN_EGGS_2225.get(item_name):
            egg_surfaces += ("minecraft:grass_block",)
        else:
            fish_actor = _FISH_STONE_TOP_SPAWN_EGGS_2225.get(item_name)
            egg_actor = fish_actor or _STONE_TOP_ONLY_SPAWN_EGGS_2225.get(item_name)
    if in_creative and egg_actor is None and item_name not in _CREATIVE_NON_EGG_ITEMS_2225:
        return result("precondition_failed")
    if legacy_oak_boat and item_name != "minecraft:oak_boat":
        return result("precondition_failed")
    if face == 0 or (face != 1 and egg_actor is None):
        return result("precondition_failed")

    clicked = blocks._observed_2225_block_state(position)
    if clicked is None:
        return result("precondition_failed")

    variant = None
    clearance = ()
    spawn_tolerance = 0.0
    needs_trusted_stack = in_creative
    dry_watercraft = False
    match item_name:
        case _ if item_name in _WATERCRAFT:
            actor_type, hull_variant = _WATERCRAFT[item_name]
            if not legacy_oak_boat:
                variant = hull_variant
            if _is_water_source(clicked):
                click_pos = spawn_offset = (0.5, 0.875, 0.5)
            else:
                if legacy_oak_boat or packets.protocol.number != 2225:
                    return result("precondition_failed")
                dry_offset = _dry_watercraft_spawn_offset(
                    blocks, position, movement.input_position, item_name, allow_corner_slab=not in_creative,
                )
                if dry_offset is None:
                    return result("precondition_failed")
                dry_watercraft = True
                click_pos, spawn_offset = (0.5, 1.0, 0.5), dry_offset
        case _ if item_name in _MINECARTS:
            if not _is_minecart_rail(clicked):
                return result("precondition_failed")
            if in_creative:
                direction = clicked.properties["rail_direction"]
                straight = clicked.name == "minecraft:rail" and direction in (0, 1)
                powered_east_west = (clicked.name == "minecraft:golden_rail" and direction == 1
                                     and clicked.properties["rail_data_bit"] == 1)
                if not (straight or powered_east_west):
                    return result("precondition_failed")
            actor_type = item_name
            click_pos = (0.5, 0.125, 0.5)
            spawn_offset = (0.5, 0.5, 0.5)
            spawn_tolerance = 0.001
        case _:
            if egg_actor is not None:
                actor_type = egg_actor
                supported_blocks = egg_surfaces
            elif item_name == "minecraft:armor_stand":
                actor_type = "minecraft:armor_stand"
                supported_blocks = ("minecraft:stone",)
                if not in_creative and packets.protocol.number == 2225:
                    supported_blocks += ("minecraft:oak_planks", "minecraft:dirt")
            elif item_name == "minecraft:end_crystal":
                actor_type = "minecraft:ender_crystal"
                supported_blocks = ("minecraft:obsidian", "minecraft:bedrock")
            else:
                return result("precondition_failed")
            if clicked.name not in supported_blocks:
                return result("precondition_failed")
            dx, dy, dz = FACE_OFFSETS[face]
            adjacent = (x + dx, y + dy, z + dz)
            head = (x + dx, y + dy + 1, z + dz)
            clearance_cells = (adjacent, head)
            water_cells = ()
            if tall_egg_radius is not None:
                clearance_cells = tuple(product(
                    range(x - tall_egg_radius, x + tall_egg_radius + 1),
                    range(y + 1, y + 4),
                    range(z - tall_egg_radius, z + tall_egg_radius + 1),
                ))
            elif fish_actor is not None:
                water_cells = _fish_egg_water_cells(blocks, adjacent, head, allow_flow=fish_actor == "minecraft:cod")
                if not water_cells:
                    return result("precondition_failed")
                clearance_cells = ((x, y + len(water_cells) + 1, z),)
            clearance = (
                *(blocks.observed_block(cell) for cell in clearance_cells),
                *(blocks.observed_block(cell, layer=1) for cell in (position, *clearance_cells, *water_cells)),
            )
            if any(block is None or block.is_air is None for block in clearance):
                return result("precondition_failed")
            spawn_offset = (0.5 + dx, dy, 0.5 + dz)
            blockers = [block for block in clearance if block.is_air is not True]
            covered_sniffer = (not in_creative and packets.protocol.number == 2225 and face == 1
                               and actor_type == "minecraft:sniffer" and clicked.name == "minecraft:grass_block"
                               and len(blockers) == 1 and blockers[0].position == head and blockers[0].layer == 0)
            if covered_sniffer:
                stone = blocks.observed_block_state(head)
                if stone is None or stone.name != "minecraft:stone" or not selected_stack_is_current():
                    return result("precondition_failed")
                spawn_tolerance = _SNIFFER_OFFSET_TOLERANCE
                needs_trusted_stack = True
            elif blockers:
                if tall_egg_radius != 1 or actor_type not in _WIDE_EGGS_WITH_STONE_OFFSET_2225 or len(blockers) != 1:
                    return result("precondition_failed")
                blocker, = blockers
                bx, by, bz = blocker.position
                side_x, side_z = bx - x, bz - z
                if (blocker.layer != 0 or by != y + 1 or abs(side_x) + abs(side_z) != 1
                    or (not in_creative and not selected_stack_is_current())):
                    return result("precondition_failed")
                stone = blocks.observed_block_state(blocker.position)
                if stone is None or stone.name != "minecraft:stone":
                    return result("precondition_failed")
                width = vanilla_entity_dimensions(packets.protocol.number)[actor_type].width
                # Use the native width precision before placing the box against the stone face.
                half_width = _float32(width / 2)
                shift = half_width - 0.5
                spawn_offset = (0.5 - side_x * shift, 1, 0.5 - side_z * shift)
                needs_trusted_stack = True
            clearance += tuple(blocks.observed_block(cell) for cell in water_cells)
            click_pos = None  # Use the shared encoder's face center.

    if timeout == 0:
        return result("timed_out")

    # AddActor carries native float32 coordinates, including when a half block rounds away.
    world_spawn = tuple(_float32(axis + offset) for axis, offset in zip(position, spawn_offset, strict=True))
    origin = None
    seen_ids = {actor.entity_id for actor in entities.snapshot()}
    finished = asyncio.get_running_loop().create_future()

    def finish(reason: _PlacementReason) -> None:
        if not finished.done():
            finished.set_result(reason)

    def on_mode_change(_mode) -> None:
        finish("precondition_failed" if submitted is False else "game_mode_changed")

    def finish_if_observed() -> None:
        if submitted is not True or spawn is None:
            return
        if unchanged_stack_report is not None:
            finish("creative_observations_complete")
        elif inventory_change is not None:
            finish("observations_complete")

    def matches_variant(actor) -> bool:
        if variant is None:
            return True
        payloads = [entry.payload for entry in actor.data.data if int(entry.id) == int(binding.ActorDataIDs.VARIANT)]
        return (len(payloads) == 1 and isinstance(payloads[0], binding.DataItemIntPayload)
                and payloads[0].value == variant)

    def on_inventory(change: InventorySlotChange) -> None:
        nonlocal inventory_baseline, inventory_change
        if (not write_started() or finished.done() or inventory_change is not None
            or inventory_baseline is None):
            return
        previous = change.before
        matches_baseline = previous == inventory_baseline
        if not observe_during_write and previous is not None:
            matches_baseline = (previous.count == inventory_baseline.count
                                and _item_identity(previous) == _item_identity(inventory_baseline))
        if matches_baseline and _one_item_decrease(previous, change.after):
            inventory_change = PlacementInventoryChange(previous, change.after)
            finish_if_observed()
        elif observe_during_write:
            # Replacement or replenishment breaks continuity with the submitted stack.
            inventory_baseline = None

    def on_packet(raw: RawPacket) -> None:
        nonlocal spawn, unchanged_stack_report
        if raw.packet_id == binding.ChangeDimensionPacket.ID:
            finish("dimension_changed")
        elif raw.packet_id == binding.DisconnectPacket.ID:
            finish("disconnected")
        elif (in_creative and submitted is True and not finished.done() and unchanged_stack_report is None
              and raw.packet_id == binding.InventoryContentPacket.ID):
            packet = packets.protocol.decode(raw)
            if packet.inventory_id == binding.ContainerID.INVENTORY and len(packet.slots) == _MAIN_INVENTORY_SIZE:
                stack = _stack_snapshot(packet.slots[slot])
                if stack == before:
                    unchanged_stack_report = stack
                    finish_if_observed()
        elif raw.packet_id == binding.AddActorPacket.ID and not finished.done() and spawn is None:
            actor = packets.protocol.decode(raw)
            entity_id = int(actor.entity_id)
            if entity_id in seen_ids:
                return
            # A retransmission of an earlier actor cannot establish a new spawn after send.
            seen_ids.add(entity_id)
            if write_started() and actor.actor_type == actor_type:
                location = (float(actor.pos.x), float(actor.pos.y), float(actor.pos.z))
                matches_position = all(isclose(actual, expected, rel_tol=0, abs_tol=spawn_tolerance)
                                       for actual, expected in zip(location, world_spawn))
                if matches_position and matches_variant(actor):
                    spawn = EntitySpawn(entity_id, int(actor.runtime_id), actor.actor_type, location)
                    finish_if_observed()

    def write_started() -> bool:
        return submitted is True or (observe_during_write and submitted is None)

    def before_send() -> None:
        nonlocal submitted, world_spawn, inventory_baseline
        if movement._changing_dimension or blocks.dimension_id != dimension:
            finish("dimension_changed")
        if blocks._closed:
            finish("disconnected")
        current = inventory.held_item
        if (finished.done() or creative.game_mode != mode
            or (in_creative and creative._game_mode_generation is not mode_generation)
            or (needs_trusted_stack and not selected_stack_is_current())
            or inventory.selection_revision != selection_revision
            or current.slot != slot or current.observed_item != before or current.predicted_count is not None
            or registry_name(before.item_id) != item_name or blocks._observed_2225_block_state(position) != clicked
            or any(blocks.observed_block(block.position, layer=block.layer) != block for block in clearance)):
            raise _PreconditionChanged
        if dry_watercraft and (movement.input_position != origin
                               or _dry_watercraft_spawn_offset(blocks, position, origin, item_name,
                                                               allow_corner_slab=not in_creative) != spawn_offset):
            raise _PreconditionChanged
        if covered_sniffer:
            displaced = _covered_sniffer_spawn(blocks, position, origin, movement)
            if displaced is None:
                raise _PreconditionChanged
            world_spawn = displaced
        if observe_during_write:
            # The transport can yield to the packet reader before its send returns.
            inventory_baseline = before
        submitted = None

    async def click() -> None:
        nonlocal origin
        origin = movement.input_position
        if origin is None:
            raise _PreconditionChanged
        await containers.click_block(position, blocks, face=face, click_pos=click_pos, _before_send=before_send)

    async def submit() -> _PlacementReason | None:
        nonlocal submitted, inventory_baseline
        try:
            await movement.wait_for_position_sync(timeout=None)
        except ConnectionError:
            return "disconnected"
        try:
            if covered_sniffer:
                # Do not interleave this origin snapshot and write with a player input action.
                async with movement._action_lock:
                    await click()
            else:
                await click()
        except _PreconditionChanged:
            return "precondition_failed"
        except Exception:
            if submitted is not False:
                return "send_failed"
            if packets._reader_end_result()[0]:
                return "disconnected"
            raise
        if legacy_oak_boat:
            observed = inventory._observed_stack(slot)
            if observed is not None and observed.count > 0 and _item_identity(observed) == _item_identity(before):
                inventory_baseline = observed
        submitted = True
        finish_if_observed()
        return None

    if in_creative:
        unsubscribe_evidence = creative.subscribe_game_mode(on_mode_change)
    else:
        try:
            unsubscribe_evidence = inventory.subscribe_inventory_changes(on_inventory, slot=slot)
        except ConnectionError:
            return result("disconnected")
    unsubscribe_packet = packets.subscribe_raw(on_packet)
    unsubscribe_end = packets.subscribe_reader_end(lambda _cause: finish("disconnected"))
    return await _wait_for_placement(
        submit(), finished, timeout, result, unsubscribe_evidence, unsubscribe_packet, unsubscribe_end,
    )
