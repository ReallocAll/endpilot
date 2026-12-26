"""Block updates, observed sub-chunks and player-initiated placement."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache, partial
from heapq import nsmallest
from itertools import product
from math import atan2, ceil, degrees, dist, floor, hypot, isclose, isfinite, isqrt, prod
from types import MappingProxyType
from typing import Literal
from weakref import WeakSet

from bedrock_protocol import DecodeError, GameType, nbt

from .block_catalog import _blocks_2225, _check_protocol, vanilla_blocks
from .block_data import (
    BlockCollisionBoxes, VanillaBlockState, _catalog, _lookup_state_ids, _state_lookup, _vanilla_state_light,
    _registry_2259, _hashes_for_name, _known_offset_plant_2259,
    _vanilla_block_identity_2193, _vanilla_state_properties, _vanilla_state_survival_break_observed, vanilla_block_state,
)
from .block_raycast import (
    BlockRaycastResult, MiningFaceResult, OutlineObservation, _UNIT_BOX, _plant_raycast_outline,
    trace_block_visibility, trace_blocks, trace_blocks_towards, trace_mining_face,
)
from .compression import PacketConnection
from .protocol import RawPacket
from .recoverable_error import RecoverableError
from .simulation import (
    _AIR_FRICTION, _DRY_CRUISE_FLOORS, _EPSILON, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _REST_SPEED,
    _horizontal_velocity, _jump_step, _manual_acceleration, _slide,
)
from .subchunks import SubChunk, _PalettedStorage, _decode_sub_chunk_actor, parse_biome_sections, parse_sub_chunk_prefix
from .terrain_storage import TerrainSectionData, _TerrainEncoder, _TerrainWriter, _cell_key, _state_bytes

# Network hash of minecraft:air.
HASHED_AIR_RUNTIME_ID = 0xDBF44120
# Reserved network ID for the minecraft:unknown placeholder.
HASHED_UNKNOWN_RUNTIME_ID = 0xFFFFFFFE
_SOURCE_WATER_HASH = 0x483B8B2A
_UNSTABLE_WATER_FOOTING = ("minecraft:ice", "minecraft:packed_ice", "minecraft:blue_ice",
                          "minecraft:frosted_ice", "minecraft:slime")


@dataclass(frozen=True, slots=True)
class _WadingShore:
    depths: tuple[int, ...]
    deep: int
    shoal: int
    length: int = 2


@dataclass(frozen=True, slots=True)
class _RoofedWaterShore:
    depth: int
    headroom: int

# Exact initial states verified to break into primary-layer source water on 2225.
_SOURCE_WATER_MINING_TARGETS = frozenset({
    3657091594,  # Kelp, kelp_age=0.
    107547877,   # Ice.
    909589632,   # Frosted ice, age=0.
    845428104,   # Sea pickle, cluster_count=0, dead_bit=0.
    274823543,   # Seagrass, sea_grass_type=default.
})
FACE_OFFSETS = {0: (0, -1, 0), 1: (0, 1, 0), 2: (0, 0, -1),
                3: (0, 0, 1), 4: (-1, 0, 0), 5: (1, 0, 0)}
_ORDINARY_MINING_REACH = 4.5
# Candidate geometry estimate from stock 2225/2259 Survival block-use observations.
_ORDINARY_USE_ON_TARGET_ESTIMATE = 7.2


# Client touch selection; server use-on range validation is separate.
def _touch_pick_range(game_mode: GameType | None) -> float:
    return 12.0 if game_mode == GameType.CREATIVE else 6.7


_ORDINARY_FLUID_BLOCKS = frozenset({
    "minecraft:water", "minecraft:flowing_water", "minecraft:lava", "minecraft:flowing_lava",
})
_CONDITIONAL_TRAVERSAL_BLOCKS = frozenset({
    "minecraft:big_dripleaf", "minecraft:small_dripleaf_block", "minecraft:powder_snow",
    "minecraft:frosted_ice", "minecraft:scaffolding", "minecraft:ladder", "minecraft:vine",
    "minecraft:weeping_vines", "minecraft:twisting_vines", "minecraft:cave_vines",
    "minecraft:cave_vines_body_with_berries", "minecraft:cave_vines_head_with_berries",
    "minecraft:fire", "minecraft:soul_fire", "minecraft:cactus", "minecraft:sweet_berry_bush", "minecraft:farmland",
    "minecraft:pointed_dripstone", "minecraft:web", "minecraft:portal", "minecraft:end_portal",
    "minecraft:end_gateway", "minecraft:bubble_column", "minecraft:trip_wire",
    "minecraft:moving_block", "minecraft:piston_arm_collision", "minecraft:sticky_piston_arm_collision",
})
_CONDITIONAL_TRAVERSAL_SUFFIXES = ("_door", "trapdoor", "fence_gate", "_pressure_plate", "campfire", "_egg")
_FALLING_BLOCKS = frozenset({
    "minecraft:sand", "minecraft:red_sand", "minecraft:gravel",
    "minecraft:suspicious_sand", "minecraft:suspicious_gravel",
})
_DIG_FLOW_OFFSETS = tuple(offset for offset in FACE_OFFSETS.values() if offset[1] >= 0)
_NAVIGATION_DIG_CONTAINERS = frozenset({
    "minecraft:barrel", "minecraft:brewing_stand", "minecraft:chiseled_bookshelf",
    "minecraft:crafter", "minecraft:decorated_pot", "minecraft:dispenser", "minecraft:dropper", "minecraft:hopper",
    "minecraft:furnace", "minecraft:lit_furnace", "minecraft:smoker", "minecraft:lit_smoker",
    "minecraft:blast_furnace", "minecraft:lit_blast_furnace",
})
# Entry cost and allowed properties of observed dry permutations. None blocks propagation.
_BLOCK_LIGHT_MATERIALS = {
    "minecraft:stone": (None, {}),
    "minecraft:cobblestone": (None, {}),
    "minecraft:deepslate": (None, {"pillar_axis": {"y"}}),
    "minecraft:dirt": (None, {}),
    "minecraft:oak_planks": (None, {}),
    "minecraft:granite": (None, {}),
    "minecraft:white_wool": (None, {}),
    "minecraft:tinted_glass": (None, {}),
    "minecraft:glowstone": (None, {}),
    "minecraft:sea_lantern": (None, {}),
    "minecraft:redstone_block": (None, {}),
    "minecraft:redstone_lamp": (None, {}),
    "minecraft:lit_redstone_lamp": (None, {}),
    **dict.fromkeys((
        "minecraft:copper_bulb", "minecraft:exposed_copper_bulb",
        "minecraft:weathered_copper_bulb", "minecraft:oxidized_copper_bulb",
        "minecraft:waxed_copper_bulb", "minecraft:waxed_exposed_copper_bulb",
        "minecraft:waxed_weathered_copper_bulb", "minecraft:waxed_oxidized_copper_bulb",
    ), (None, {"lit": {0, 1}, "powered_bit": {0, 1}})),
    "minecraft:glass": (1, {}),
    "minecraft:end_rod": (1, {"facing_direction": {0, 1, 2, 3, 4, 5}}),
    "minecraft:lantern": (1, {"hanging": {0, 1}}),
    "minecraft:soul_lantern": (1, {"hanging": {0, 1}}),
    "minecraft:torch": (1, {"torch_facing_direction": {"top", "east", "west", "north", "south"}}),
    "minecraft:soul_torch": (1, {"torch_facing_direction": {"top"}}),
    "minecraft:ice": (3, {}),
    "minecraft:cauldron": (3, {"cauldron_liquid": {"water"}, "fill_level": {6}}),
}
_MAX_LIGHT = 15
# These liquid states retain their verified sky behavior. Water has a separate native height rule.
_SKY_LIGHT_LIQUID_STATES = {
    "minecraft:water": ({"liquid_depth": 0}, {"liquid_depth": 1}, {"liquid_depth": 2}),
    "minecraft:cauldron": (
        {"cauldron_liquid": "water", "fill_level": 6}, {"cauldron_liquid": "lava", "fill_level": 6},
    ),
}
_SKY_LIGHT_UNRESOLVED_BLOCKS = _ORDINARY_FLUID_BLOCKS | {
    "minecraft:cauldron", "minecraft:bubble_column", "minecraft:kelp", "minecraft:seagrass",
    "minecraft:info_update", "minecraft:info_update2", "minecraft:client_request_placeholder_block",
}
_CREATIVE_MINING_OBSERVATION_TIMEOUT = 15
# Ordinary wood doors verified against protocol 2225 vanilla ray hits.
_WOOD_DOOR_OUTLINE_NAMES = frozenset({
    "minecraft:acacia_door", "minecraft:bamboo_door", "minecraft:birch_door", "minecraft:cherry_door",
    "minecraft:crimson_door", "minecraft:dark_oak_door", "minecraft:jungle_door", "minecraft:mangrove_door",
    "minecraft:pale_oak_door", "minecraft:poplar_door", "minecraft:spruce_door", "minecraft:warped_door",
    "minecraft:wooden_door",
})
_WOOD_PRESSURE_PLATE_NAMES = frozenset(name.removesuffix('_door') + '_pressure_plate'
                                       for name in _WOOD_DOOR_OUTLINE_NAMES)
_WOOD_DOOR_PANEL_THICKNESS = 0.1825
# Inclusive lower and exclusive upper section indices for vanilla dimensions.
_VANILLA_SECTION_RANGES = {0: (-4, 20), 1: (0, 8), 2: (0, 16)}
# Bedrock r26_u6 palette indices and collision boxes checked against vanilla explosion exposure.
_EXPLOSION_COLLISION_SHAPES = {
    2791: (),  # Unpressed stone button, facing_direction=1.
    3317: ((0., 0., 0., 1., 1., 1.),),  # Stone.
    21904: ((0., 0.5, 0., 1., 1., 1.),),  # Top smooth stone slab.
}

async def _prepare_block_palette(protocol: int = 2225) -> None:
    if protocol == 2259:
        if not _registry_2259.cache_info().currsize:
            def load_2259():
                _registry_2259()
                vanilla_blocks(2259)
            await asyncio.to_thread(load_2259)
        return
    if (_catalog.cache_info().currsize and _state_lookup.cache_info().currsize
            and _blocks_2225.cache_info().currsize):
        return

    def load() -> None:
        _catalog()
        _state_lookup()
        vanilla_blocks(2225)

    await asyncio.to_thread(load)


def _is_falling_block(name: str) -> bool:
    return name in _FALLING_BLOCKS or name.endswith("_concrete_powder")


def _publisher_bounds(packet) -> tuple[int, int, int, int]:
    x, z, radius = packet.position.x, packet.position.z, packet.radius
    return ((x - radius) >> 4, (x + radius) >> 4, (z - radius) >> 4, (z + radius) >> 4)


def _column_in_bounds(bounds: tuple[int, int, int, int] | None, x: int, z: int) -> bool:
    if bounds is None:
        return True
    min_x, max_x, min_z, max_z = bounds
    return min_x <= x <= max_x and min_z <= z <= max_z


def _mining_position(position, *, label: str = "mining position") -> tuple[int, int, int]:
    position = tuple(position)
    if len(position) != 3 or any(type(axis) is not int for axis in position):
        raise ValueError(f"{label} must contain three integer coordinates")
    return position


@dataclass(frozen=True, slots=True)
class BlockUpdate:
    position: tuple[int, int, int]
    runtime_id: int
    layer: int


@dataclass(frozen=True, slots=True)
class BlockObservation:
    """Observed runtime ID and air status when established by the server's data."""

    position: tuple[int, int, int]
    runtime_id: int | None
    layer: int
    is_air: bool | None


@dataclass(frozen=True, slots=True)
class BlockStateObservation:
    """An independent snapshot of an observed vanilla block state."""

    position: tuple[int, int, int]
    runtime_id: int | None
    layer: int
    name: str
    properties: Mapping[str, int | str]
    light_emission: int | None = field(default=None, kw_only=True, compare=False)
    light_filter: int | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "position", tuple(self.position))
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))


@dataclass(frozen=True, slots=True)
class BlockState:
    """An independent vanilla block state with a runtime ID and exact properties."""

    runtime_id: int
    name: str
    properties: Mapping[str, int | str]
    light_emission: int | None = field(default=None, kw_only=True, compare=False)
    light_filter: int | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))


def vanilla_block_state_from_properties(
    name: str, properties: Mapping[str, bool | int | str], *, hashed: bool, protocol: int = 2225,
) -> BlockState | None:
    """Resolve an exact vanilla block state offline, or return None if it is unknown."""
    _check_protocol(protocol)
    if type(name) is not str or not isinstance(properties, Mapping) or type(hashed) is not bool:
        return None
    ids = _lookup_state_ids(name, properties, protocol=protocol)
    if ids is None:
        return None
    index, network_hash = ids
    runtime = network_hash if hashed else index
    if runtime is None:
        return None
    canonical = _vanilla_state_properties(name, runtime, hashed=hashed, protocol=protocol)
    emission, light_filter = _vanilla_state_light(runtime, hashed=hashed, protocol=protocol)
    return BlockState(runtime, name, canonical,
                      light_emission=emission, light_filter=light_filter)


@dataclass(frozen=True, slots=True)
class DimensionBounds:
    """The inclusive lower and exclusive upper block Y used to interpret terrain sections."""

    dimension_id: int
    min_y: int
    max_y_exclusive: int
    source: Literal["vanilla_default", "dimension_data"]

    @property
    def _sections(self) -> tuple[int, int]:
        return self.min_y // 16, self.max_y_exclusive // 16


@dataclass(frozen=True, slots=True)
class ColumnCoverage:
    """Server announcements and observed coverage for one column in the active dimension."""

    dimension_id: int
    column: tuple[int, int]
    announced: bool
    requested_section_ys: tuple[int, ...]
    received_section_ys: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ColumnCoverageEvent:
    """Current loaded coverage, or the last coverage of an unloaded column."""

    kind: Literal["loaded", "coverage", "unloaded"]
    coverage: ColumnCoverage


class ColumnCoverageInvalidated(RuntimeError):
    def __init__(self, reason: Literal["unloaded", "dimension_changed"]):
        self.reason = reason
        super().__init__(f"column coverage invalidated: {reason}")


_CoverageSelection = tuple[tuple[tuple[int, int], range], ...]
_CoverageWaiter = tuple[_CoverageSelection, asyncio.Future[tuple[ColumnCoverage, ...]]]


@dataclass(frozen=True, slots=True)
class BlockChange:
    dimension_id: int
    before: BlockObservation | None
    after: BlockObservation


@dataclass(frozen=True, slots=True)
class BlockEntityUpdate:
    """A direct block entity update with an independently mutable NBT root."""

    dimension_id: int
    position: tuple[int, int, int]
    data: nbt.CompoundTag


@dataclass(slots=True)
class _ColumnCoverage:
    announced: bool = False
    requestable_sections: range = range(0)
    announced_air_sections: range = range(0)
    pending: set[int] = field(default_factory=set)
    requested: set[int] = field(default_factory=set)
    received: set[int] = field(default_factory=set)
    biomes: tuple[_PalettedStorage, ...] = ()


@dataclass(frozen=True, slots=True)
class MiningTarget:
    """Current held block and face requested by the client."""

    position: tuple[int, int, int]
    face: int


_MiningAbortReason = Literal[
    "stopped", "replaced", "timeout", "cancelled", "respawn", "dimension_changed", "disconnected", "closed",
    "failed",
]


@dataclass(frozen=True, slots=True)
class MiningEvent:
    """An observed end to a mining attempt in its original dimension.

    A completed event carries the first observed main-layer air at the target.
    The update can come from any cause. An aborted event carries a local reason.
    """

    kind: Literal["completed", "aborted"]
    dimension_id: int
    target: MiningTarget
    block: BlockObservation | None = None
    reason: _MiningAbortReason | None = None


@dataclass(slots=True)
class _MiningAttempt:
    dimension_id: int
    target: MiningTarget
    expiry: asyncio.TimerHandle | None = None


class MiningFaceUnavailable(RuntimeError):
    """Automatic face selection could not safely submit START."""

    def __init__(self, status: Literal["excluded", "unknown", "no_sample", "target_changed"]):
        self.status = status
        super().__init__(f"automatic mining face unavailable: {status}")


class MiningAborted(RuntimeError):
    """Mining was interrupted, or an unconfirmed release prevents a new break."""


@dataclass(slots=True)
class _MiningOperation:
    epoch: int
    interrupted: asyncio.Future[None]
    released: asyncio.Future[tuple[bool, int | None, Exception | None]]
    send_actions: Callable | None = None
    attempt: _MiningAttempt | None = None
    accepts_stop: bool = True
    interruption: Literal["stopped", "replaced"] | None = None
    release_requested: bool = False
    release_previous_hold: MiningTarget | None = None
    pending_release: asyncio.Task | None = None
    successor: asyncio.Future[bool] | None = None
    stop_release: asyncio.Task | None = None


@dataclass(slots=True, eq=False)
class _SourceWaterMining:
    before: BlockObservation
    automatic_face: bool
    changed: bool = False
    receipt: RawPacket | None = None

    def observe(self, runtime_id: int | None, *, direct_update: RawPacket | None = None) -> None:
        if not self.changed and runtime_id != self.before.runtime_id:
            self.changed = True
            if runtime_id == _SOURCE_WATER_HASH:
                self.receipt = direct_update


@dataclass(frozen=True, slots=True)
class BlockMatch:
    """An observed block in a search snapshot, with its name when known."""

    position: tuple[int, int, int]
    name: str | None
    runtime_id: int | None
    distance_squared: int


@dataclass(frozen=True, slots=True)
class BlockSearchResult:
    """Matches from the cache and the query's completeness."""

    center: tuple[int, int, int]
    dimension_id: int
    matches: tuple[BlockMatch, ...]
    complete: bool


def _sphere_is_covered(radius: int, resolved: int) -> bool:
    # Each X/Y row contains an odd number of Z coordinates. Stop once the
    # sphere needs more cells than the cache resolved, even for large radii.
    remaining = resolved
    squared = radius * radius
    for dx in range(-radius, radius + 1):
        cross_section = squared - dx * dx
        span = isqrt(cross_section)
        for dy in range(-span, span + 1):
            remaining -= 2 * isqrt(cross_section - dy * dy) + 1
            if remaining < 0:
                return False
    return remaining == 0


def _vein_rows(
    center: tuple[int, int, int], distance: int,
    low: tuple[int, int, int], high: tuple[int, int, int], *, shift: int = 0,
) -> Iterator[tuple[int, int, range]]:
    """Yield block or section rows intersecting both the Manhattan ball and box."""
    cx, cy, cz = center
    lx, ly, lz = low
    hx, hy, hz = high
    width = 1 << shift
    nearest_z = max(lz - cz, cz - hz, 0)
    span_x = distance - max(ly - cy, cy - hy, 0) - nearest_z
    left, right = max(lx, cx - span_x), min(hx, cx + span_x)
    if left > right:
        return
    for x in range(left >> shift, (right >> shift) + 1):
        x0 = x << shift
        remaining = distance - max(max(lx, x0) - cx, cx - min(hx, x0 + width - 1), 0)
        span_y = remaining - nearest_z
        bottom, top = max(ly, cy - span_y), min(hy, cy + span_y)
        for y in range(bottom >> shift, (top >> shift) + 1):
            y0 = y << shift
            span_z = remaining - max(max(ly, y0) - cy, cy - min(hy, y0 + width - 1), 0)
            yield x, y, range(max(lz, cz - span_z) >> shift, (min(hz, cz + span_z) >> shift) + 1)


def _vein_box_mask(section: tuple[int, int, int], low: tuple[int, int, int], high: tuple[int, int, int]) -> int:
    sx, sy, sz = (axis << 4 for axis in section)
    xs = range(max(0, low[0] - sx), min(15, high[0] - sx) + 1)
    ys = range(max(0, low[1] - sy), min(15, high[1] - sy) + 1)
    lz, hz = max(0, low[2] - sz), min(15, high[2] - sz)
    if not xs or not ys or lz > hz:
        return 0
    row = ((1 << (hz - lz + 1)) - 1) << lz
    plane = sum(row << (y << 4) for y in ys)
    return sum(plane << (x << 8) for x in xs)


def _vein_bit(x: int, y: int, z: int) -> int:
    return 1 << (256 * (x & 15) + 16 * (y & 15) + (z & 15))


class _NavigationTerrainReads:
    def __init__(self):
        self.cells = {}
        self.sections = set()
        self.coverage = {}
        self.changed = False

    def read(self, key):
        section = self.section(key)
        cells = self.cells.get(section)
        if cells is None:
            self.cells[section] = {key}
        else:
            cells.add(key)

    @staticmethod
    def section(key):
        x, y, z, _ = key
        return x >> 4, y >> 4, z >> 4


class Blocks:
    def __init__(self, packets, movement, inventory, *, hashed_runtime_ids: bool = False,
                 custom_blocks: bool = False, dimension_id: int = 0,
                 player_game_type: str | None = None, player_unique_id: int | None = None,
                 _verified_vanilla_palette_protocol: int | None = None,
                 _publish_error: Callable[[RecoverableError], None] | None = None,
                 _terrain_storage: _TerrainWriter | None = None):
        self.packets = packets
        self.movement = movement
        self.inventory = inventory
        self.hashed_runtime_ids = hashed_runtime_ids
        self._protocol = getattr(packets.protocol, "number", None)
        self._custom_blocks = custom_blocks
        self._verified_vanilla_palette_protocol = _verified_vanilla_palette_protocol
        self.dimension_id = dimension_id
        self._player_game_type = player_game_type
        self._game_mode: Callable[[], GameType | None] | None = None
        self._player_unique_id = player_unique_id
        self._publish_error = _publish_error
        self._mining_lock = asyncio.Lock()
        self._mining_target: MiningTarget | None = None
        self._mining_release_unconfirmed = False
        self._mining_completed = False
        self._mining_generation = 0
        self._mining_epoch = 0
        self._mining_close: tuple[str, BaseException | None] | None = None
        self._mining_operation: _MiningOperation | None = None
        self._mining_attempt: _MiningAttempt | None = None
        self._mining_observers: dict[object, Callable[[MiningEvent], None]] = {}
        self._source_water_targets: dict[tuple[int, int, int], set[_SourceWaterMining]] = {}
        self._published_bounds: tuple[int, int, int, int] | None = None
        self._dimension_definitions: dict[int, DimensionBounds] = {}
        self._replayed_dimension_data: deque[tuple[RawPacket, tuple[DimensionBounds, ...]]] = deque()
        self._updates: dict[tuple[int, int, int, int], int] = {}
        self._sub_chunks: dict[tuple[int, int, int], SubChunk | None] = {}
        self._terrain_storage = _terrain_storage
        self._terrain_epoch = 0
        self._navigation_revision = 0
        self._navigation_terrain_reads = WeakSet()
        self._collect_navigation_reads: _NavigationTerrainReads | None = None
        if _terrain_storage is not None:
            self._terrain_encoder = _TerrainEncoder(_terrain_storage.session, self._terrain_value)
        self._block_entities: dict[tuple[int, int, int], dict[tuple[int, int, int], nbt.CompoundTag]] = {}
        self._decode_block_entity = getattr(nbt, "decode_network_compound", None)
        if self._decode_block_entity is None and packets.protocol.number == 2225:
            self._decode_block_entity = self._decode_block_entity_packet
        self._observe_block_entity = None
        self._unsubscribe = None
        self._unsubscribe_end = None
        self._request_column: Callable[[tuple[int, int], range], None] | None = None
        self._coverage: dict[tuple[int, int], _ColumnCoverage] = {}
        self._missing_sections: set[tuple[int, int, int]] | None = None
        self._sub_chunk_failures: list[Callable[[tuple[int, int, int]], None]] = []
        self._passage_clicks: dict[tuple[int, tuple[int, int, int]], object] = {}
        self._column_waiters: dict[tuple[int, int], list[_CoverageWaiter]] = {}
        self._column_observers: list[Callable[[ColumnCoverageEvent], None]] = []
        self._section_replacement_observers: list[Callable[[int, tuple[int, int, int]], None]] = []
        self._stationary_jump_section_observer: Callable[[tuple[int, int, int]], None] | None = None
        self._stationary_jump_unload_observer: Callable[[Callable[[tuple[int, int]], bool]], None] | None = None
        self._block_observers: dict[
            Callable[[BlockChange], None], tuple[int | None, Callable[[int, int], None] | None],
        ] = {}
        self._block_entity_observers: dict[object, Callable[[], None]] = {}
        self._last_replayed_block_entity: RawPacket | None = None
        self._applied_block_entity: tuple[RawPacket, int, tuple[int, int, int], nbt.CompoundTag] | None = None
        self._closed = False

    def start(
        self, *, observe_block_entity: Callable[
            [tuple[int, int, int], nbt.CompoundTag | None, nbt.CompoundTag | None], None,
        ] | None = None,
        replayed_dimension_packets: Iterable[RawPacket] = (),
    ) -> None:
        self._observe_block_entity = observe_block_entity
        for raw in replayed_dimension_packets:
            PacketConnection._notify((self._prime_dimension_data,), raw)
        self._unsubscribe = self.packets.subscribe_raw(self._on_packet)
        self._unsubscribe_end = self.packets.subscribe_reader_end(self._end_observation)

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._unsubscribe_end is not None:
            self._unsubscribe_end()
            self._unsubscribe_end = None
        self._observe_block_entity = None
        self._end_observation(closed=True)

    def _end_observation(
        self, cause: BaseException | None = None, *, disconnected: bool = False, closed: bool = False,
    ) -> None:
        if self._closed:
            return
        self._closed = True
        if disconnected:
            message = "server disconnected while mining"
        elif cause is not None:
            message = "packet stream lost while waiting"
        else:
            message = "mining session is closed"
        self._mining_close = (message, cause)
        self._invalidate_mining("closed" if closed else "disconnected")
        self._dimension_definitions.clear()
        self._replayed_dimension_data.clear()
        self._updates.clear()
        self._sub_chunks.clear()
        self._block_entities.clear()
        self._last_replayed_block_entity = None
        self._applied_block_entity = None
        self._published_bounds = None
        self._request_column = None

        def failure():
            error = ConnectionError("world observation ended")
            error.__cause__ = cause
            return error

        self._invalidate_columns(self.dimension_id, failure, lambda column: True)
        self._column_observers.clear()
        self._sub_chunk_failures.clear()
        self._block_observers.clear()
        self._section_replacement_observers.clear()
        self._stationary_jump_section_observer = None
        self._stationary_jump_unload_observer = None
        for remove in self._block_entity_observers.values():
            remove()
        self._block_entity_observers.clear()
        if self._mining_observers:
            asyncio.get_running_loop().call_soon(self._mining_observers.clear)

    def _on_packet(self, raw) -> None:
        if self._closed:
            return
        self._applied_block_entity = None
        b = self.packets.protocol.binding
        if raw.packet_id == b.ChangeDimensionPacket.ID:
            self._invalidate_mining("dimension_changed")
            previous_dimension = self.dimension_id
            new_dimension = int(self.packets.protocol.decode(raw).dimension_id)
            self.dimension_id = new_dimension
            if self._terrain_storage is not None:
                self._terrain_epoch += 1
            leave_callbacks = []
            if previous_dimension != new_dimension:
                for observer, (dimension, on_leave) in tuple(self._block_observers.items()):
                    if on_leave is not None and dimension == previous_dimension:
                        del self._block_observers[observer]
                        leave_callbacks.append(on_leave)
            self._published_bounds = None
            self._updates.clear()
            self._sub_chunks.clear()
            self._block_entities.clear()
            self._invalidate_columns(previous_dimension, lambda: ColumnCoverageInvalidated("dimension_changed"),
                                     lambda column: True)
            self._notify_observers(leave_callbacks, previous_dimension, new_dimension)
        elif raw.packet_id == b.DimensionDataPacket.ID:
            if self._replayed_dimension_data and raw is self._replayed_dimension_data[0][0]:
                _, definitions = self._replayed_dimension_data.popleft()
            else:
                definitions = self._decode_dimension_data(raw)
            for bounds in definitions:
                dimension = bounds.dimension_id
                if dimension == self.dimension_id and self._section_range(dimension) != bounds._sections:
                    for state in self._coverage.values():
                        state.biomes = ()
                        if state.announced_air_sections:
                            state.announced_air_sections = range(0)
                            self._navigation_revision += 1
                self._dimension_definitions[dimension] = bounds
        elif raw.packet_id == b.LevelChunkPacket.ID:
            self._observe_column(self.packets.protocol.decode(raw))
        elif raw.packet_id == b.BlockActorDataPacket.ID:
            replaying = self._last_replayed_block_entity is not None
            if raw is self._last_replayed_block_entity:
                self._last_replayed_block_entity = None
            packet = self.packets.protocol.decode(raw)
            pos = (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z))
            if self._column_is_published(pos[0] >> 4, pos[2] >> 4):
                root = nbt.CompoundTag(packet.data)
                self._set_block_entity(pos, root)
                if self._block_entity_observers and not replaying:
                    self._applied_block_entity = (raw, self.dimension_id, pos, root)
        elif raw.packet_id == b.UpdateBlockPacket.ID:
            packet = self.packets.protocol.decode(raw)
            self._apply_update(packet, int(packet.layer), direct_update=raw)
        elif raw.packet_id == b.UpdateSubChunkBlocksPacket.ID:
            packet = self.packets.protocol.decode(raw)
            for layer, changes in enumerate((packet.blocks_changed.standards, packet.blocks_changed.extras)):
                for change in changes:
                    self._apply_update(change, layer)
        elif raw.packet_id == b.SubChunkPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.dimension_type) != self.dimension_id:
                return
            center = packet.center_pos
            for entry in packet.sub_chunk_data:
                delta = entry.sub_chunk_pos_offset
                key = (int(center.x) + int(delta.x),
                       int(center.y) + int(delta.y), int(center.z) + int(delta.z))
                if not self._column_is_published(key[0], key[2]):
                    continue
                result = entry.result.name
                if result == "SUCCESS_ALL_AIR":
                    self._set_sub_chunk(key, None)
                elif result == "SUCCESS":
                    data = entry.serialized_sub_chunk
                    if data is None:
                        self._set_section_block_entities(key, {})
                        self._notify_observers(self._sub_chunk_failures, key)
                        continue
                    diagnostic = None
                    try:
                        chunk, offset = parse_sub_chunk_prefix(data)
                    except ValueError as error:
                        self._set_section_block_entities(key, {})
                        self._notify_observers(self._sub_chunk_failures, key)
                        diagnostic = RecoverableError("blocks", raw.packet_id, type(error).__name__, str(error))
                    else:
                        try:
                            roots = self._read_section_block_entities(key, data, offset)
                        except ValueError as error:
                            # A partially decoded tail cannot attest to the current contents of this section.
                            roots = {}
                            diagnostic = RecoverableError(
                                "blocks", raw.packet_id, type(error).__name__, "could not decode SubChunk block entities",
                            )
                        self._set_sub_chunk(key, chunk, roots)
                    if diagnostic is not None and self._publish_error is not None:
                        self._publish_error(diagnostic)
                elif self._sub_chunk_failures:
                    self._notify_observers(self._sub_chunk_failures, key)
        elif raw.packet_id == b.NetworkChunkPublisherUpdatePacket.ID:
            bounds = _publisher_bounds(self.packets.protocol.decode(raw))
            if bounds != self._published_bounds:
                self._published_bounds = bounds
                self._navigation_revision += 1
                for key in tuple(self._sub_chunks):
                    if not self._column_is_published(key[0], key[2]):
                        del self._sub_chunks[key]
                        for reads in self._navigation_terrain_reads:
                            reads.changed |= key in reads.sections or key in reads.cells
                for pos in tuple(self._updates):
                    if not self._column_is_published(pos[0] >> 4, pos[2] >> 4):
                        del self._updates[pos]
                        for reads in self._navigation_terrain_reads:
                            reads.changed |= pos in reads.cells.get(reads.section(pos), ())
                for section in tuple(self._block_entities):
                    if not self._column_is_published(section[0], section[2]):
                        self._set_section_block_entities(section, {})
                self._invalidate_columns(self.dimension_id, lambda: ColumnCoverageInvalidated("unloaded"),
                                         lambda column: not self._column_is_published(*column))
        elif raw.packet_id == b.DisconnectPacket.ID:
            self._end_observation(disconnected=True)
        elif raw.packet_id == b.RespawnPacket.ID:
            if self._own_ready_respawn(raw):
                self._invalidate_mining("respawn")
        elif raw.packet_id == b.SetPlayerGameTypePacket.ID:
            self._player_game_type = self.packets.protocol.decode(raw).player_game_type.name
        elif raw.packet_id == b.UpdatePlayerGameTypePacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.target_player) == self._player_unique_id:
                self._player_game_type = packet.player_game_type.name

    def _own_ready_respawn(self, raw) -> bool:
        b = self.packets.protocol.binding
        packet = self.packets.protocol.decode(raw)
        player_id = None if self.movement is None else self.movement.player_id
        return (packet.runtime_id in (0, player_id)
                and packet.state == b.PlayerRespawnState.READY_TO_SPAWN)

    def _invalidate_mining(self, reason: _MiningAbortReason) -> None:
        self._mining_epoch += 1
        self._mining_target = None
        self._mining_completed = False
        operation = self._mining_operation
        if operation is not None:
            self._cancel_mining_successor(operation)
            if not operation.interrupted.done():
                operation.interrupted.set_result(None)
            if operation.pending_release is not None:
                operation.pending_release.cancel()
        self._end_mining_attempt(reason=reason)

    @property
    def published_bounds(self) -> tuple[int, int, int, int] | None:
        return self._published_bounds

    def _column_is_published(self, x: int, z: int) -> bool:
        return _column_in_bounds(self._published_bounds, x, z)

    def _decode_dimension_data(self, raw: RawPacket) -> tuple[DimensionBounds, ...]:
        definitions = []
        for definition in self.packets.protocol.decode(raw).dimension_definitions.values():
            minimum = int(definition.min_y)
            height = int(definition.height_range)
            lower, upper = minimum // 16, (minimum + height) // 16
            if minimum % 16 == height % 16 == 0 and -128 <= lower < upper <= 128:
                definitions.append(DimensionBounds(int(definition.dimension_type), minimum, minimum + height,
                                                   "dimension_data"))
        return tuple(definitions)

    def _prime_dimension_data(self, raw: RawPacket) -> None:
        # The reader replays the same RawPacket objects in order. Cache decoded
        # definitions for early reads, then apply them to terrain during replay.
        definitions = ()
        try:
            definitions = self._decode_dimension_data(raw)
        finally:
            self._replayed_dimension_data.append((raw, definitions))

    def _section_range(self, dimension: int) -> tuple[int, int] | None:
        bounds = self._dimension_definitions.get(dimension)
        return _VANILLA_SECTION_RANGES.get(dimension) if bounds is None else bounds._sections

    @property
    def dimension_bounds(self) -> DimensionBounds | None:
        if self._closed:
            return None
        dimension = self.dimension_id
        for _, definitions in reversed(self._replayed_dimension_data):
            for bounds in reversed(definitions):
                if bounds.dimension_id == dimension:
                    return bounds
        bounds = self._dimension_definitions.get(dimension)
        if bounds is None and (self._protocol == 2225 or self._verified_vanilla_palette_protocol == self._protocol == 2259):
            sections = _VANILLA_SECTION_RANGES.get(dimension)
            if sections is not None:
                lower, upper = sections
                return DimensionBounds(dimension, 16 * lower, 16 * upper, "vanilla_default")
        return bounds

    def _observe_column(self, packet) -> None:
        x, z = column = (int(packet.pos.x), int(packet.pos.z))
        if int(packet.dimension_id) != self.dimension_id or not self._column_is_published(x, z):
            return
        if getattr(packet, "is_client_biome_update", False):
            state = self._coverage.get(column)
            if state is not None:
                state.biomes = ()
            return
        state = self._coverage.setdefault(column, _ColumnCoverage())
        state.announced = True
        state.biomes = ()
        state.requestable_sections = range(0)
        bounds = self._section_range(self.dimension_id)
        limit = packet.client_request_sub_chunk_limit
        announced_air = range(0)
        if bounds is not None and not packet.cache_enabled and limit is not None:
            lower, upper = bounds
            stop = upper if limit == -1 else min(upper, lower + int(limit))
            state.requestable_sections = range(lower, stop)
            if (limit >= 0 and self._protocol == 2225 and packet.sub_chunks_count == 0
                    and bounds == _VANILLA_SECTION_RANGES.get(self.dimension_id)):
                # A limited stock request column advertises empty sections above its request range.
                announced_air = range(stop, upper)
        if announced_air != state.announced_air_sections:
            state.announced_air_sections = announced_air
            self._navigation_revision += 1
        if bounds is None or packet.cache_enabled:
            return
        lower, upper = bounds
        if limit is not None:
            diagnostic = None
            if (self._protocol == 2225 and bounds == _VANILLA_SECTION_RANGES.get(self.dimension_id)
                    and packet.sub_chunks_count == 0):
                try:
                    state.biomes = parse_biome_sections(packet.serialized_chunk, upper - lower)
                except ValueError as error:
                    # A failed biome decode leaves block announcements and requests intact.
                    diagnostic = RecoverableError("blocks", packet.ID, type(error).__name__, str(error))
            if self._request_column is not None:
                self._request_column(column, state.requestable_sections)
            if diagnostic is not None and self._publish_error is not None:
                self._publish_error(diagnostic)
            return
        count = int(packet.sub_chunks_count)
        if not 0 < count <= upper - lower:
            return
        data = packet.serialized_chunk
        sections = []
        for index in range(count):
            section, size = parse_sub_chunk_prefix(data)
            y = int.from_bytes(data[2:3], signed=True) if data[0] == 9 else lower + index
            if lower <= y < upper:
                sections.append((y, section))
            data = data[size:]
        for y, section in sections:
            self._set_sub_chunk((x, y, z), section)

    @staticmethod
    def _notify_observers(observers, *args) -> None:
        for callback in tuple(observers):
            try:
                callback(*args)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "world observer failed", "exception": error, "callback": callback,
                })

    def _apply_update(self, change, layer: int, *, direct_update: RawPacket | None = None) -> None:
        position = (int(change.pos.x), int(change.pos.y), int(change.pos.z))
        if not self._column_is_published(position[0] >> 4, position[2] >> 4):
            return
        before = self.observed_block(position, layer=layer) if self._block_observers else None
        runtime_id = int(change.runtime_id)
        key = (*position, layer)
        if self._updates.get(key) != runtime_id:
            self._navigation_revision += 1
            section = _NavigationTerrainReads.section(key)
            affected = [reads for reads in self._navigation_terrain_reads
                        if not reads.changed and key in reads.cells.get(section, ())]
            if affected:
                if before is None:
                    before = self.observed_block(position, layer=layer)
                if before is None or before.runtime_id != runtime_id:
                    for reads in affected:
                        reads.changed = True
        self._updates[key] = runtime_id
        storage = self._terrain_storage
        if storage is not None and storage.accepting:
            storage.sparse(self.dimension_id, position, layer, self._terrain_encoder, runtime_id)
        if layer == 0:
            if self._source_water_targets:
                for water in self._source_water_targets.get(position, ()):
                    water.observe(runtime_id, direct_update=direct_update)
            self._observe_mining_air(position)
            self._set_block_entity(position, None)
        if self._block_observers:
            after = self.observed_block(position, layer=layer)
            if after is not None and before != after:
                self._notify_observers(self._block_observers, BlockChange(self.dimension_id, before, after))

    def _set_sub_chunk(self, key: tuple[int, int, int], chunk: SubChunk | None, block_entities=None) -> None:
        self._navigation_revision += 1
        replacing = key in self._sub_chunks
        updates = {pos for pos in self._updates if _NavigationTerrainReads.section(pos) == key}
        same = replacing and self._sub_chunks[key] == chunk
        previous = {}
        for reads in self._navigation_terrain_reads:
            reads.changed |= not replacing and key in reads.sections
            if not reads.changed and key in reads.cells:
                cells = reads.cells[key] & updates if same else reads.cells[key]
                previous[reads] = {pos: self.observed_block(pos[:3], layer=pos[3]) for pos in cells}
        self._sub_chunks[key] = chunk
        for pos in updates:
            del self._updates[pos]
        for reads, observations in previous.items():
            reads.changed = any(value != self.observed_block(pos[:3], layer=pos[3])
                                for pos, value in observations.items())
        if self._stationary_jump_section_observer is not None:
            self._stationary_jump_section_observer(key)
        # A packet can apply multiple descriptions of the same section.
        for position, watches in self._source_water_targets.items():
            x, y, z = position
            if (x >> 4, y >> 4, z >> 4) == key:
                current = self.observed_block(position)
                runtime_id = None if current is None else current.runtime_id
                for water in watches:
                    water.observe(runtime_id)
        storage = self._terrain_storage
        if storage is not None and storage.accepting:
            storage.full(self.dimension_id, key, self._terrain_encoder, chunk)
        attempt = self._mining_attempt
        target = self.mining_target if attempt is None else attempt.target
        if target is not None:
            ax, ay, az = target.position
            if (ax >> 4, ay >> 4, az >> 4) == key:
                self._observe_mining_air((ax, ay, az))
        self._set_section_block_entities(key, block_entities or {})
        x, y, z = key
        column = (x, z)
        state = self._coverage.setdefault(column, _ColumnCoverage())
        if replacing and self._section_replacement_observers:
            self._notify_observers(self._section_replacement_observers, self.dimension_id, key)
        if y in state.received:
            return
        kind = "coverage" if state.received else "loaded"
        state.received.add(y)
        for columns, future in self._column_waiters.get(column, ()):
            if not future.done():
                snapshots = self._coverage_if_ready(columns)
                if snapshots is not None:
                    future.set_result(snapshots)
        if self._column_observers:
            snapshot = self._snapshot(column, self.dimension_id, state)
            self._notify_observers(self._column_observers, ColumnCoverageEvent(kind, snapshot))

    def _block_entity(self, position: tuple[int, int, int]) -> nbt.CompoundTag | None:
        x, y, z = position
        section = self._block_entities.get((x >> 4, y >> 4, z >> 4))
        return None if section is None else section.get(position)

    def observed_block_entity(self, position: tuple[int, int, int]) -> nbt.CompoundTag | None:
        """Return an independent copy of the current server-observed root."""
        root = self._block_entity(position)
        return None if root is None else nbt.CompoundTag(root)

    def _set_block_entity(self, position, root):
        x, y, z = position
        key = (x >> 4, y >> 4, z >> 4)
        section = self._block_entities.get(key)
        previous = None if section is None else section.get(position)
        if root is not None:
            self._block_entities.setdefault(key, {})[position] = root
        elif section is not None:
            section.pop(position, None)
            if not section:
                del self._block_entities[key]
        if self._observe_block_entity is not None:
            self._observe_block_entity(position, previous, root)

    def _set_section_block_entities(self, key, roots):
        previous = self._block_entities.pop(key, {})
        if roots:
            self._block_entities[key] = roots
        if self._observe_block_entity is not None:
            for position in previous.keys() | roots.keys():
                self._observe_block_entity(position, previous.get(position), roots.get(position))

    def _decode_block_entity_packet(self, data: bytes, offset: int) -> tuple[nbt.CompoundTag, int]:
        packet,end=_decode_sub_chunk_actor(self.packets.protocol.binding,data,offset)
        return packet.data,end

    def _read_section_block_entities(self, key, data, offset):
        decode = self._decode_block_entity
        if decode is None:
            return {}
        roots = {}
        while offset < len(data):
            root, next_offset = decode(data, offset)
            if not offset < next_offset <= len(data):
                return {}
            offset = next_offset
            if not all(axis in root and isinstance(root[axis], nbt.IntTag) for axis in "xyz"):
                return {}
            position = tuple(root[axis].value for axis in "xyz")
            if tuple(value >> 4 for value in position) != key:
                continue
            if position in roots:
                return {}
            roots[position] = root
        return roots

    @staticmethod
    def _snapshot(column, dimension_id, state) -> ColumnCoverage:
        if state is None:
            return ColumnCoverage(dimension_id, column, False, (), ())
        return ColumnCoverage(dimension_id, column, state.announced,
                              tuple(sorted(state.requested)), tuple(sorted(state.received)))

    def _invalidate_columns(self, dimension_id, failure, invalidated) -> None:
        if self._stationary_jump_unload_observer is not None:
            self._stationary_jump_unload_observer(invalidated)
        for (x, _, z), watches in self._source_water_targets.items():
            if invalidated((x >> 4, z >> 4)):
                for water in watches:
                    water.observe(None)
        for column, waiters in tuple(self._column_waiters.items()):
            if invalidated(column):
                for _, future in waiters:
                    if not future.done():
                        future.set_exception(failure())
        removed = [(column, self._coverage.pop(column)) for column in tuple(self._coverage) if invalidated(column)]
        for column, state in removed:
            if state.received and self._column_observers:
                snapshot = self._snapshot(column, dimension_id, state)
                self._notify_observers(self._column_observers, ColumnCoverageEvent("unloaded", snapshot))

    def column_coverage(self, column: tuple[int, int]) -> ColumnCoverage:
        self._validate_column(column)
        self._read_navigation_coverage(column)
        return self._snapshot(column, self.dimension_id, self._coverage.get(column))

    @staticmethod
    def _validate_column(column: tuple[int, int]) -> None:
        if not isinstance(column, tuple) or len(column) != 2 or any(type(axis) is not int for axis in column):
            raise ValueError("column must be a pair of integer section coordinates")

    async def wait_for_column_coverage(
        self, column: tuple[int, int], sections: range, *, timeout: float = 15,
    ) -> ColumnCoverage:
        snapshot, = await self._wait_for_coverage(((column, sections),), timeout)
        return snapshot

    async def wait_for_terrain_coverage(
        self, columns: Mapping[tuple[int, int], range], *, timeout: float = 15,
    ) -> tuple[ColumnCoverage, ...]:
        if not isinstance(columns, Mapping):
            raise TypeError("columns must be a mapping of column coordinates to section ranges")
        selection = tuple(columns.items())
        if not selection:
            raise ValueError("columns must not be empty")
        return await self._wait_for_coverage(selection, timeout)

    def _coverage_if_ready(self, columns: _CoverageSelection) -> tuple[ColumnCoverage, ...] | None:
        for column, sections in columns:
            state = self._coverage.get(column)
            if state is None or not all(y in state.received for y in sections):
                return None
        return tuple(self._snapshot(column, self.dimension_id, self._coverage[column]) for column, _ in columns)

    async def _wait_for_coverage(self, columns: _CoverageSelection, timeout: float) -> tuple[ColumnCoverage, ...]:
        for column, sections in columns:
            self._validate_column(column)
            if not isinstance(sections, range) or sections.step != 1 or not -128 <= sections.start < sections.stop <= 128:
                raise ValueError("sections must be a nonempty ascending range within [-128, 128)")
        if self._closed:
            raise ConnectionError("world observation ended")
        if any(not self._column_is_published(*column) for column, _ in columns):
            raise ColumnCoverageInvalidated("unloaded")
        snapshots = self._coverage_if_ready(columns)
        if snapshots is not None:
            return snapshots
        future = asyncio.get_running_loop().create_future()
        entry = (columns, future)
        for column, _ in columns:
            self._column_waiters.setdefault(column, []).append(entry)
        try:
            async with asyncio.timeout(timeout):
                return await future
        finally:
            for column, _ in columns:
                waiters = self._column_waiters[column]
                waiters.remove(entry)
                if not waiters:
                    del self._column_waiters[column]

    def subscribe_column_coverage(self, callback: Callable[[ColumnCoverageEvent], None]) -> Callable[[], None]:
        if self._closed:
            raise ConnectionError("world observation ended")
        return PacketConnection._subscribe(self._column_observers, callback)

    def _subscribe_section_replacements(
        self, callback: Callable[[int, tuple[int, int, int]], None],
    ) -> Callable[[], None]:
        if self._closed:
            raise ConnectionError("world observation ended")
        return PacketConnection._subscribe(self._section_replacement_observers, callback)

    def subscribe_block_changes(
        self, callback: Callable[[BlockChange], None], *, dimension_id: int | None = None,
        position: tuple[int, int, int] | None = None, layer: int | None = None,
        on_dimension_leave: Callable[[int, int], None] | None = None,
    ) -> Callable[[], None]:
        if self._closed:
            raise ConnectionError("world observation ended")
        if on_dimension_leave is not None and dimension_id is None:
            dimension_id = self.dimension_id

        def filtered(change):
            if ((dimension_id is None or dimension_id == change.dimension_id)
                    and (position is None or position == change.after.position)
                    and (layer is None or layer == change.after.layer)):
                callback(change)

        observers = self._block_observers
        observers[filtered] = (dimension_id, on_dimension_leave)

        def unsubscribe():
            observers.pop(filtered, None)

        return unsubscribe

    def subscribe_block_entity_updates(
        self, callback: Callable[[BlockEntityUpdate], None], *,
        position: tuple[int, int, int] | None = None, dimension_id: int | None = None,
    ) -> Callable[[], None]:
        if self._closed or self.packets._reader_end_result()[0]:
            raise ConnectionError("world observation ended")
        registrations = self._block_entity_observers
        if not registrations:
            # Retained login terrain is replayed before any newly received packets.
            actor_id = self.packets.protocol.binding.BlockActorDataPacket.ID
            self._last_replayed_block_entity = next(
                (raw for raw in reversed(self.packets._replayed) if raw.packet_id == actor_id), None,
            )
        key = object()

        def observe(raw):
            applied = self._applied_block_entity
            if applied is None or raw is not applied[0] or key not in registrations:
                return
            _, dimension, pos, root = applied
            if ((position is None or position == pos)
                    and (dimension_id is None or dimension_id == dimension)):
                self._notify_observers((callback,), BlockEntityUpdate(dimension, pos, nbt.CompoundTag(root)))

        def unsubscribe():
            remove = registrations.pop(key, None)
            if remove is not None:
                remove()

        # Join the raw dispatch snapshot so registration inside a raw callback starts with the next packet.
        registrations[key] = self.packets.subscribe_raw(observe)
        return unsubscribe

    def observed_block(self, position: tuple[int, int, int], *, layer: int = 0) -> BlockObservation | None:
        """Return the latest observation, or None until the server describes this layer."""
        x, y, z = position
        cell = (x, y, z, layer)
        if self._collect_navigation_reads is not None:
            self._collect_navigation_reads.read(cell)
        cache = getattr(self, "_navigation_block_cache", None)
        if cache is not None:
            revision, cached = cache
            if revision != self._navigation_revision:
                cached.clear()
                self._navigation_block_cache = self._navigation_revision, cached
            elif cell in cached:
                return cached[cell]
        runtime_id = self._updates.get(cell)
        if runtime_id is None:
            key = (x >> 4, y >> 4, z >> 4)
            chunk = self._sub_chunks.get(key)
            if chunk is None:
                self._read_navigation_coverage((key[0], key[2]))
                if not self._section_observed(key):
                    if self._missing_sections is not None:
                        self._missing_sections.add(key)
                    return None
            if chunk is not None:
                runtime_id = chunk.get_block(x & 15, y & 15, z & 15, layer)
            if runtime_id is None:
                if layer == 1:
                    # A complete section with no extra layer describes empty space there.
                    return BlockObservation(position, None, layer, True)
                if layer == 0 and chunk is None:
                    runtime_id = HASHED_AIR_RUNTIME_ID if self.hashed_runtime_ids else None
                    return BlockObservation(position, runtime_id, layer, True)
                return None
        if self.hashed_runtime_ids:
            is_air = None if runtime_id == HASHED_UNKNOWN_RUNTIME_ID else runtime_id == HASHED_AIR_RUNTIME_ID
        else:
            state = self._vanilla_state(runtime_id)
            is_air = None if state is None else state.is_air
        result = BlockObservation(position, runtime_id, layer, is_air)
        if cache is not None:
            # Only direct update/chunk observations reach here. Announced air,
            # missing sections and absent layers still traverse their normal
            # coverage/missing-evidence path each time.
            cached[cell] = result
        return result

    @contextmanager
    def _cache_navigation_blocks(self):
        """Reuse immutable direct observations during one synchronous search slice."""
        previous = getattr(self, "_navigation_block_cache", None)
        self._navigation_block_cache = self._navigation_revision, {}
        try:
            yield
        finally:
            self._navigation_block_cache = previous

    def _terrain_value(self, runtime_id: int) -> bytes:
        state = self._vanilla_state(runtime_id)
        if self.hashed_runtime_ids:
            is_air = None if runtime_id == HASHED_UNKNOWN_RUNTIME_ID else runtime_id == HASHED_AIR_RUNTIME_ID
        else:
            is_air = None if state is None else state.is_air
        if is_air:
            return _state_bytes(runtime_id, True, "minecraft:air", {})
        if state is None:
            return _state_bytes(runtime_id, is_air, None, {})
        properties = _vanilla_state_properties(state.name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        return _state_bytes(runtime_id, is_air, state.name, properties)

    def _current_terrain_column(self, column: tuple[int, int]) -> dict[int, TerrainSectionData]:
        encoder = self._terrain_encoder
        cx, cz = column
        coverage = self._coverage.get(column)
        bases = {} if coverage is None else {
            y: encoder.base(self._sub_chunks[cx, y, cz]) for y in coverage.received
        }
        changes = {}
        for (x, y, z, layer), runtime_id in self._updates.items():
            if x >> 4 == cx and z >> 4 == cz:
                changes.setdefault(y >> 4, {})[_cell_key(x, y, z, layer)] = encoder.cell(runtime_id)
        return {y: TerrainSectionData._create(bases.get(y), changes.get(y, {})) for y in bases.keys() | changes.keys()}

    def _observed_2225_block_state(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockStateObservation | None:
        """Read state for ordinary actions with a supported hashed registry."""
        return self.observed_block_state(position, layer=layer) if self._protocol in (2225,2259) else None

    def _can_read_block_state(self) -> bool:
        return self._protocol == getattr(self.packets.protocol, "number", None) and (
            self._protocol == 2225 or self._protocol == self._verified_vanilla_palette_protocol == 2193
            or (self._protocol == self._verified_vanilla_palette_protocol == 2259
                and self.hashed_runtime_ids and not self._custom_blocks)
        )

    def observed_block_state(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockStateObservation | None:
        if layer < 0 or not self._can_read_block_state():
            return None
        observation = self.observed_block(position, layer=layer)
        if observation is None:
            return None
        position, runtime_id, layer = observation.position, observation.runtime_id, observation.layer
        if observation.is_air is True:
            x, y, z = position
            # An all-air section can supply a synthesized hash. An explicit
            # air ID still needs the server's verified vanilla palette.
            empty = runtime_id is None or (
                (x, y, z, layer) not in self._updates and self._sub_chunks.get((x >> 4, y >> 4, z >> 4), False) is None
            )
            emission, light_filter = (0, 0) if empty else self._state_light(runtime_id)
            return BlockStateObservation(
                position, runtime_id, layer, "minecraft:air", {}, light_emission=emission, light_filter=light_filter,
            )
        if runtime_id is None:
            return None
        state = self._block_state_details(runtime_id)
        if state is None:
            return None
        emission, light_filter = self._state_light(runtime_id)
        return BlockStateObservation(
            position, runtime_id, layer, *state, light_emission=emission, light_filter=light_filter,
        )

    def block_state_by_id(self, runtime_id: int) -> BlockState | None:
        if not isinstance(runtime_id, int) or isinstance(runtime_id, bool):
            return None
        if self.hashed_runtime_ids and -(1 << 31) <= runtime_id < 0:
            runtime_id &= 0xFFFFFFFF
        if not 0 <= runtime_id <= 0xFFFFFFFF:
            return None
        state = self._block_state_details(runtime_id)
        if state is None:
            return None
        emission, light_filter = self._state_light(runtime_id)
        return BlockState(runtime_id, *state, light_emission=emission, light_filter=light_filter)

    def _state_light(self, runtime_id: int) -> tuple[int | None, int | None]:
        if (self._protocol not in (2225,2259) or self._custom_blocks
                or (self._protocol==2259 and not self._can_read_block_state())):
            return None, None
        return _vanilla_state_light(runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)

    def _block_state_details(self, runtime_id: int) -> tuple[str, dict[str, int | str]] | None:
        if not self._can_read_block_state():
            return None
        if self._protocol == 2193:
            return _vanilla_block_identity_2193(runtime_id, hashed=self.hashed_runtime_ids)
        state = self._vanilla_state(runtime_id)
        if state is None:
            return None
        properties = _vanilla_state_properties(state.name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        return state.name, properties

    def _block_light_material(
        self, position: tuple[int, int, int],
    ) -> tuple[int | None, int, int] | None:
        """Return entry cost, emission to neighbors, and the cell's own minimum light."""
        primary = self.observed_block(position)
        if primary is None:
            return None
        extra = self.observed_block(position, layer=1)
        if extra is None or extra.is_air is not True:
            return None
        if primary.is_air is True:
            return 1, 0, 0
        state = self._block_state_details(primary.runtime_id)
        if state is None:
            return None
        name, properties = state
        if name == "minecraft:glass_pane" and self._state_light(primary.runtime_id) == (0, 0):
            return 1, 0, 0
        if name == "minecraft:cauldron" and properties == {"cauldron_liquid": "lava", "fill_level": 6}:
            # Its own light already dominates every path through the cell, whatever the entry cost.
            return None, _MAX_LIGHT, _MAX_LIGHT
        material = _BLOCK_LIGHT_MATERIALS.get(name)
        if material is None:
            return None
        entry_cost, allowed = material
        if properties.keys() != allowed.keys() or any(value not in allowed[key] for key, value in properties.items()):
            return None
        emission, _ = self._state_light(primary.runtime_id)
        return None if emission is None else (entry_cost, emission, emission if entry_cost is not None else 0)

    def block_light(self, position: tuple[int, int, int]) -> int | None:
        if (self._closed or self._protocol != 2225 or self._custom_blocks
                or not isinstance(position, tuple) or len(position) != 3
                or any(type(axis) is not int for axis in position)):
            return None
        material_at = cache(self._block_light_material)
        target = material_at(position)
        if target is None:
            return None
        entry_cost, _, best = target
        if entry_cost is None or best == _MAX_LIGHT:
            return best

        frontiers = [[] for _ in range(_MAX_LIGHT)]
        frontiers[0].append((position, entry_cost))
        cheapest = {position: 0}
        unknown_bound = 0
        for cost, frontier in enumerate(frontiers):
            if best >= _MAX_LIGHT - cost or unknown_bound > _MAX_LIGHT - cost:
                break
            for point, entry_cost in frontier:
                if cheapest[point] != cost:
                    continue
                # Searching backward crosses the edge that entered the current cell.
                next_cost = cost + entry_cost
                upper = _MAX_LIGHT - next_cost
                if upper <= best or upper < unknown_bound:
                    continue
                x, y, z = point
                for dx, dy, dz in FACE_OFFSETS.values():
                    neighbor = (x + dx, y + dy, z + dz)
                    if next_cost >= cheapest.get(neighbor, _MAX_LIGHT):
                        continue
                    cheapest[neighbor] = next_cost
                    material = material_at(neighbor)
                    if material is None:
                        unknown_bound = max(unknown_bound, upper)
                        continue
                    neighbor_cost, emission, _ = material
                    best = max(best, emission - next_cost)
                    if neighbor_cost is not None:
                        frontiers[next_cost].append((neighbor, neighbor_cost))
        return best if best >= unknown_bound else None

    def _sky_light_material(self, position: tuple[int, int, int]) -> tuple[int, bool | None] | None:
        """Return ordinary entry cost and whether the direct sky column passes this cell."""
        primary = self.observed_block(position)
        if primary is None:
            return None
        extra = self.observed_block(position, layer=1)
        if extra is None or extra.is_air is not True:
            return None
        if primary.is_air is True:
            return 1, True
        state = self._vanilla_state(primary.runtime_id)
        if state is None:
            return None
        name = state.name
        _, light_filter = self._state_light(primary.runtime_id)
        if light_filter is None:
            return None
        if name in _SKY_LIGHT_UNRESOLVED_BLOCKS:
            supported = _SKY_LIGHT_LIQUID_STATES.get(name)
            if supported is None or _vanilla_state_properties(
                name, primary.runtime_id, hashed=self.hashed_runtime_ids,
                protocol=self._protocol,
            ) not in supported:
                return None
            return light_filter, False
        if light_filter:
            return light_filter, False
        if name in ("minecraft:glass", "minecraft:glass_pane"):
            return 1, True
        if name in ("minecraft:oak_slab", "minecraft:smooth_stone_slab"):
            return 1, False
        if name == "minecraft:sculk_shrieker" and _vanilla_state_properties(
            name, primary.runtime_id, hashed=self.hashed_runtime_ids,
            protocol=self._protocol,
        ) == {"active": 0, "can_summon": 0}:
            return 1, True
        # Native column heights also check HalfSlab, which the palette does not expose.
        return 1, None

    def sky_light(self, position: tuple[int, int, int]) -> int | None:
        if (self._closed or self._protocol != 2225 or self._custom_blocks or self.dimension_id != 0
                or not isinstance(position, tuple) or len(position) != 3
                or any(type(axis) is not int for axis in position)):
            return None
        bounds = self.dimension_bounds
        if bounds is None or (bounds.min_y, bounds.max_y_exclusive) != (-64, 320):
            return None
        if not bounds.min_y <= position[1] < bounds.max_y_exclusive:
            return None
        top_y = bounds.max_y_exclusive - 1

        @cache
        def material_at(point: tuple[int, int, int]) -> tuple[int, bool | None] | None:
            material = self._sky_light_material(point)
            # A filter at the world ceiling can differ from the ordinary in-bounds path model.
            if (material is not None and point[1] == top_y
                    and material[0] < _MAX_LIGHT and material[1] is False):
                return None
            return material

        target = material_at(position)
        if target is None:
            return None
        if target[0] == _MAX_LIGHT:
            return 0

        def cost_to_sky(allow_unknown: bool, limit: int) -> int | None:
            vertical: dict[tuple[int, int, int], bool] = {}

            def passes(point: tuple[int, int, int]) -> bool:
                material = material_at(point)
                return allow_unknown if material is None else material[0] < _MAX_LIGHT

            def passes_direct(point: tuple[int, int, int]) -> bool:
                material = material_at(point)
                direct = None if material is None else material[1]
                return allow_unknown if direct is None else direct

            def direct(point: tuple[int, int, int]) -> bool:
                x, y, z = point
                # A blocked top cell rules out the entire column, even across
                # a long gap in the terrain observations below it.
                top = (x, top_y, z)
                reaches_top = vertical.get(top)
                if reaches_top is None:
                    vertical[top] = reaches_top = passes_direct(top)
                if not reaches_top:
                    return False
                ray = []
                while True:
                    above = (x, y, z)
                    reaches_sky = vertical.get(above)
                    if reaches_sky is not None:
                        break
                    if not passes_direct(above):
                        vertical[above] = reaches_sky = False
                        break
                    ray.append(above)
                    y += 1
                vertical.update(dict.fromkeys(ray, reaches_sky))
                return reaches_sky

            frontiers = [[] for _ in range(limit + 1)]
            frontiers[0].append(position)
            cheapest = {position: 0}
            for cost, frontier in enumerate(frontiers):
                for point in frontier:
                    if cheapest[point] != cost:
                        continue
                    if direct(point):
                        return cost
                    # Searching backward crosses the edge that entered the current cell.
                    material = material_at(point)
                    following_cost = cost + (1 if material is None else material[0])
                    if following_cost > limit:
                        continue
                    x, y, z = point
                    for dx, dy, dz in FACE_OFFSETS.values():
                        neighbor = (x + dx, y + dy, z + dz)
                        if not bounds.min_y <= neighbor[1] < bounds.max_y_exclusive:
                            continue
                        if following_cost >= cheapest.get(neighbor, limit + 1):
                            continue
                        if passes(neighbor):
                            cheapest[neighbor] = following_cost
                            frontiers[following_cost].append(neighbor)
            return None

        # Allow unobserved cells and unresolved direct columns for the brightest possible result.
        # Only a known path at the same cost can prove that result.
        brightest = cost_to_sky(True, _MAX_LIGHT - 1)
        if brightest is None:
            return 0
        known = cost_to_sky(False, brightest)
        return _MAX_LIGHT - brightest if known == brightest else None

    def observed_block_collision_boxes(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockCollisionBoxes | None:
        if (self._protocol not in (2225,2259) or layer < 0
                or (self._protocol==2259 and not self._can_read_block_state())):
            return None
        observation = self.observed_block(position, layer=layer)
        if observation is None:
            return None
        if observation.is_air is True:
            return ()
        state = self._vanilla_state(observation.runtime_id)
        if state is None:
            return None
        if ((self._protocol == 2225 and state.name == "minecraft:acacia_door")
                or (self._protocol == 2259 and state.name in _WOOD_DOOR_OUTLINE_NAMES)):
            if layer != 0 or self._custom_blocks:
                return None
            box = self._paired_wood_door_box(position, state.name, observation.runtime_id, require_dry=True)
            return None if box is None else (box,)
        if state.dry_collision_boxes is None:
            return state.collision_boxes
        if layer != 0 or self._custom_blocks:
            return None
        extra = self.observed_block(position, layer=1)
        return state.dry_collision_boxes if extra is not None and extra.is_air is True else None

    def _static_traversal_shapes(
        self, position: tuple[int, int, int],
    ) -> tuple[BlockCollisionBoxes, BlockCollisionBoxes] | Literal[False] | None:
        """Return support and body shapes for ordinary dry movement through a cell."""
        if (self._protocol not in (2225,2259) or self._custom_blocks
                or (self._protocol==2259 and not self._can_read_block_state())):
            return None
        support, body = [], []
        for layer in (0, 1):
            observed = self.observed_block(position, layer=layer)
            if observed is None:
                return None
            if observed.is_air is True:
                continue
            state = self._vanilla_state(observed.runtime_id)
            if state is None or (self._protocol==2259 and state.collision_boxes is None):
                return None
            if (state.unsafe_support or state.piston_face is not None or _is_falling_block(state.name)
                    or state.name in _CONDITIONAL_TRAVERSAL_BLOCKS
                    or state.name.endswith(_CONDITIONAL_TRAVERSAL_SUFFIXES)):
                return False
            if state.name in _ORDINARY_FLUID_BLOCKS:
                # Dry traversal may overhang a fluid below the feet, but cannot enter it or stand on it.
                body.append(_UNIT_BOX)
                continue
            boxes = self.observed_block_collision_boxes(position, layer=layer)
            if boxes is None:
                return None
            solids = tuple(box for box in boxes if all(box[i] < box[i + 3] for i in range(3)))
            body.extend(solids)
            if state.friction != 0.6:
                continue
            if solids and state.name == "minecraft:snow_layer":
                backing = self._snow_layer_support(position)
                if backing is not True:
                    return backing
            support.extend(solids)
        return tuple(support), tuple(body)

    def observed_biome(self, position: tuple[int, int, int]) -> int | None:
        """Return the current column's observed biome ID at an integer block position."""
        x, y, z = position
        state = self._coverage.get((x >> 4, z >> 4))
        if state is None or not state.biomes:
            return None
        lower, _ = self._section_range(self.dimension_id)
        section = (y >> 4) - lower
        if not 0 <= section < len(state.biomes):
            return None
        return state.biomes[section].get(x & 15, y & 15, z & 15)

    def _vanilla_state(self, runtime_id: int | None) -> VanillaBlockState | None:
        if (runtime_id is None or self._protocol not in (2225,2259)
                or (self._custom_blocks and not self.hashed_runtime_ids)
                or (self._protocol==2259 and not self._can_read_block_state())):
            return None
        return vanilla_block_state(runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)

    def _outline_at(self, position: tuple[int, int, int]) -> OutlineObservation:
        observation = self.observed_block(position)
        if observation is None:
            return None, True
        if observation.is_air:
            return (), False
        state = self._vanilla_state(observation.runtime_id)
        if (self._protocol == 2259 and state is not None and state.outline is None
                and state.dry_collision_boxes == ()
                and _known_offset_plant_2259(observation.runtime_id)):
            extra = self.observed_block(position, layer=1)
            return _plant_raycast_outline(position, state.name, {}, protocol=2259,
                                          empty_extra_layer=extra is not None and extra.is_air is True)
        return (None, True) if state is None else (state.outline, state.unresolved_overhang)

    def _public_raycast_outline_at(
        self, position: tuple[int, int, int], *, include_plant_outlines: bool = True,
    ) -> OutlineObservation:
        outline = self._outline_at(position)
        if outline[0] is not None or self._custom_blocks:
            return outline
        block = self.observed_block(position)
        state = None if block is None else self._vanilla_state(block.runtime_id)
        if state is None:
            return outline
        if self._protocol == 2259:
            if state.name not in _WOOD_DOOR_OUTLINE_NAMES:
                return outline
            box = self._paired_wood_door_box(position, state.name, block.runtime_id, require_dry=True)
            return outline if box is None else (box, False)
        if include_plant_outlines and state.name in ("minecraft:bamboo", "minecraft:dandelion", "minecraft:poppy"):
            properties = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
            extra = self.observed_block(position, layer=1)
            return _plant_raycast_outline(position, state.name, properties,
                                          empty_extra_layer=extra is not None and extra.is_air is True)
        if outline[1] or state.name not in _WOOD_DOOR_OUTLINE_NAMES:
            return outline
        box = self._paired_wood_door_box(position, state.name, block.runtime_id)
        return outline if box is None else (box, False)

    def _paired_wood_door_properties(
        self, position: tuple[int, int, int], name: str, runtime_id: int,
    ) -> tuple[tuple[int, int, int], Mapping[str, int | str], Mapping[str, int | str]] | None:
        half = _vanilla_state_properties(name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        if not half:
            return None
        x, y, z = position
        other_position = (x, y - 1 if half["upper_block_bit"] else y + 1, z)
        other = self.observed_block_state(other_position)
        if other is None or other.name != name:
            return None
        lower, upper = (other.properties, half) if half["upper_block_bit"] else (half, other.properties)
        if lower["upper_block_bit"] or not upper["upper_block_bit"]:
            return None
        # Protocol 2259 reports the open bit on both halves. An inconsistent
        # observation, including a partially received change, proves no panel.
        if self._protocol == 2259 and (
                name not in _WOOD_DOOR_OUTLINE_NAMES or lower["open_bit"] != upper["open_bit"]
                or lower["minecraft:cardinal_direction"] != upper["minecraft:cardinal_direction"]):
            return None
        # Stock 2225 oak selection uses the lower facing even when the upper facing differs.
        if (name != "minecraft:wooden_door"
                and lower["minecraft:cardinal_direction"] != upper["minecraft:cardinal_direction"]):
            return None
        return other_position, lower, upper

    def _paired_wood_door_box(
        self, position: tuple[int, int, int], name: str, runtime_id: int, *, require_dry: bool = False,
    ) -> tuple[float, float, float, float, float, float] | None:
        pair = self._paired_wood_door_properties(position, name, runtime_id)
        if pair is None:
            return None
        other_position, lower, upper = pair
        if self._protocol == 2259:
            # The ordinary open wooden panel is the only new paired shape.
            # Closed doors and unavailable auxiliary layers remain unproved.
            if not lower["open_bit"]:
                return None
            require_dry = True
        facing = lower["minecraft:cardinal_direction"]
        if require_dry or upper["minecraft:cardinal_direction"] != facing:
            for cell in (position, other_position):
                extra = self.observed_block(cell, layer=1)
                if extra is None or extra.is_air is not True:
                    return None

        east_west = facing in ("east", "west")
        if lower["open_bit"]:
            axis = 0 if east_west else 2
            low_side = (facing in ("east", "south")) != bool(upper["door_hinge_bit"])
        else:
            axis = 2 if east_west else 0
            low_side = facing in ("south", "west")
        box = list(_UNIT_BOX)
        if low_side:
            box[axis + 3] = _WOOD_DOOR_PANEL_THICKNESS
        else:
            box[axis] = 1 - _WOOD_DOOR_PANEL_THICKNESS
        return tuple(box)

    def _raycast_public_view(
        self, pose: tuple[tuple[float, float, float] | None, tuple[float, float]] | None, max_distance: float,
        *, include_plant_outlines: bool = True,
    ) -> BlockRaycastResult:
        eye, rotation = (None, (0.0, 0.0)) if pose is None else pose
        return trace_blocks(
            eye, rotation, dimension_id=self.dimension_id, max_distance=max_distance,
            outline_at=lambda position: self._public_raycast_outline_at(position, include_plant_outlines=include_plant_outlines),
        )

    def _raycast_public_towards(
        self, eye: tuple[float, float, float] | None, point: tuple[float, float, float], max_distance: float,
    ) -> BlockRaycastResult:
        return trace_blocks_towards(eye, point, dimension_id=self.dimension_id,
                                    max_distance=max_distance, outline_at=self._public_raycast_outline_at)

    def can_see_block(self, position: tuple[int, int, int], *,
                      eye: tuple[float, float, float] | None = None) -> bool | None:
        if self._closed or self.packets._reader_end_result()[0] or not self.movement._can_send_input:
            return None
        target = self.observed_block(position)
        if target is None or target.is_air is None:
            return None
        if eye is None:
            eye, _ = self.movement.raycast_pose
        return trace_block_visibility(eye, position, dimension_id=self.dimension_id,
                                      outline_at=self._public_raycast_outline_at)

    def _explosion_collision_at(
        self, position: tuple[int, int, int],
    ) -> tuple[tuple[float, ...], ...] | None:
        """Return block-local collision boxes for exposure, or None for unresolved terrain."""
        if self._protocol != 2225:
            return None
        block = self.observed_block(position)
        if block is None or block.is_air is None:
            return None
        extra = self.observed_block(position, layer=1)
        if extra is None or extra.is_air is not True:
            return None
        if block.is_air:
            return ()
        runtime_id = block.runtime_id
        if runtime_id is None:
            return None
        index = _catalog()[1].get(runtime_id, -1) if self.hashed_runtime_ids else runtime_id
        return _EXPLOSION_COLLISION_SHAPES.get(index)

    def raycast_block(self, max_distance: float) -> BlockRaycastResult:
        return self._raycast_view(self.movement.raycast_pose, max_distance)

    def _raycast_view(
        self, pose: tuple[tuple[float, float, float] | None, tuple[float, float]] | None, max_distance: float,
    ) -> BlockRaycastResult:
        eye, rotation = (None, (0.0, 0.0)) if pose is None else pose
        return trace_blocks(eye, rotation, dimension_id=self.dimension_id,
                            max_distance=max_distance, outline_at=self._outline_at)

    def raycast_block_towards(self, point: tuple[float, float, float], max_distance: float) -> BlockRaycastResult:
        eye, _ = self.movement.raycast_pose
        return trace_blocks_towards(eye, point, dimension_id=self.dimension_id,
                                    max_distance=max_distance, outline_at=self._outline_at)

    def mining_face(self, position: tuple[int, int, int]) -> MiningFaceResult:
        return self._sample_mining_face(position)

    def can_mine_block(self, position: tuple[int, int, int], *, creative: bool = False,
                       creative_hand: Literal["minecraft:air", "minecraft:diamond_sword"] | None = None,
                       creative_size: tuple[float | None, float | None] = (None, None)) -> bool | None:
        if (self._protocol not in (2225,2259) or self._custom_blocks or self._closed
                or (self._protocol==2259 and (creative or not self._can_read_block_state()))
                or self.packets._reader_end_result()[0] or self.movement._changing_dimension):
            return None
        block = self.observed_block(position)
        if block is None:
            return None
        if block.runtime_id is None:
            return False if block.is_air is True else None
        state = self._vanilla_state(block.runtime_id)
        if state is None:
            return None
        if state.is_air:
            return False
        if creative:
            if (creative_hand is None or state.name not in ("minecraft:dirt", "minecraft:obsidian")
                    or (creative_hand == "minecraft:diamond_sword" and state.name != "minecraft:dirt")
                    or _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)):
                return None
        elif state.name in _ORDINARY_FLUID_BLOCKS or vanilla_blocks(self._protocol)[state.name].hardness < 0:
            return False
        if not self.movement._can_send_input or self.movement._stationary_mining_pose() is None:
            return None
        if creative and not self._creative_mining_stance(creative_size):
            return None
        status = self._sample_mining_face(position, encoded=True).status
        if creative:
            return creative_hand == "minecraft:air" if status == "hit" else None
        if status == "excluded":
            return False
        if status == "hit" and _vanilla_state_survival_break_observed(block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol):
            return True
        return None

    def _creative_mining_stance(self, size: tuple[float | None, float | None]) -> bool:
        width, height = size
        if (width is None or height is None or not isclose(width, .6, abs_tol=.001)
                or not isclose(height, 1.8, abs_tol=.001)):
            return False
        movement = self.movement
        motion = movement.state
        feet = movement.observed_feet_position
        if (motion.moving or motion.sneaking or movement._pose_candidate is not None or movement._pose_intents
                or movement._entity_cursor_pose() is None or feet is None or motion.feet_position is None
                or dist(feet, motion.feet_position) > .01):
            return False
        x, y, z = feet
        feet_cell_y = floor(y)
        plane_y = round(y)
        if feet_cell_y < plane_y:
            # The float32 eye height can place feet just below an integer surface.
            wire_eye_y = self.packets.protocol.binding.Vec3(y=plane_y + 1.62).y
            if movement.position[1] == wire_eye_y:
                feet_cell_y = plane_y
        half_width = width / 2
        body = product(range(floor(x - half_width), ceil(x + half_width)),
                       range(feet_cell_y, ceil(y + height)),
                       range(floor(z - half_width), ceil(z + half_width)))
        return all(self._stance_clearance(cell) is True for cell in body)

    @property
    def _pick_range(self) -> float:
        return _touch_pick_range(self._game_mode() if self._game_mode is not None else None)

    @property
    def ordinary_mining_selection_range(self) -> float:
        # Planning and ordinary collection use the verified Survival Touch
        # selection range. Creative and unknown-mode selection retain the
        # existing conservative planning limit; selection is not a break receipt.
        if getattr(self, "_player_game_type", None) == "SURVIVAL":
            return self._pick_range
        return _ORDINARY_MINING_REACH

    def _ordinary_survival_touch_use_on(self) -> bool:
        return (getattr(self, "_player_game_type", None) == "SURVIVAL"
                and getattr(self, "_protocol", None) in (2225, 2259))

    @property
    def ordinary_use_on_selection_range(self) -> float:
        """Touch selection range for a verified ordinary block-use candidate."""
        if self._ordinary_survival_touch_use_on():
            return _touch_pick_range(GameType.SURVIVAL)
        return 4.0

    def ordinary_use_on_candidate(
        self, eye: tuple[float, float, float], clicked_position: tuple[int, int, int],
        hit_point: tuple[float, float, float], *, max_distance: float,
    ) -> bool:
        """Screen a visible hit for ordinary block-use planning.

        Callers must independently prove that the hit belongs to the requested
        clicked block and face. Both eye and hit point are world coordinates;
        the clicked position is the integer transaction target, not its center
        or a placement destination. This does not raycast, submit a transaction
        or guarantee any server effect.

        For known Survival on 2225/2259, additionally screen eye-to-integer
        target distance using the observed ~7.2-block use-on boundary. This
        is a candidate estimate, not an official server rejection rule.
        Explicit smaller selection budgets remain valid; other modes and
        protocols use the caller's existing budget without the extra estimate.
        """
        clicked_position = _mining_position(clicked_position, label="clicked block position")
        if (len(eye) != 3 or len(hit_point) != 3
                or not all(map(isfinite, (*eye, *hit_point, max_distance))) or max_distance < 0):
            raise ValueError("expected finite eye, hit point and nonnegative selection distance")
        if self._ordinary_survival_touch_use_on():
            max_distance = min(max_distance, self.ordinary_use_on_selection_range)
            if dist(eye, clicked_position) > _ORDINARY_USE_ON_TARGET_ESTIMATE:
                return False
        return dist(eye, hit_point) <= max_distance

    def ordinary_use_on_hit(
        self, clicked_position: tuple[int, int, int], point: tuple[float, float, float],
        *, max_distance: float,
    ) -> BlockRaycastResult:
        """Sample an ordinary block-use candidate from the current input eye.

        The requested point sets the ray direction, not the actual hit point.
        Preserve unknown and first-hit blockers. A hit on the clicked block
        that fails the candidate geometry is a selection miss, not evidence
        that the ray is clear. This read does not submit any input.
        """
        clicked_position = _mining_position(clicked_position, label="clicked block position")
        if not isfinite(max_distance) or max_distance < 0:
            raise ValueError("expected a finite nonnegative selection distance")
        if self._ordinary_survival_touch_use_on():
            max_distance = min(max_distance, self.ordinary_use_on_selection_range)
        eye, _ = self.movement.raycast_pose
        ray = self._raycast_public_towards(eye, point, max_distance)
        if ray.status != "hit" or ray.position != clicked_position:
            return ray
        if eye is None or ray.click_pos is None:
            return BlockRaycastResult("unknown", self.dimension_id)
        hit_point = tuple(cell + offset for cell, offset in zip(clicked_position, ray.click_pos, strict=True))
        if not self.ordinary_use_on_candidate(eye, clicked_position, hit_point, max_distance=max_distance):
            return BlockRaycastResult("miss", self.dimension_id)
        return ray

    @property
    def ordinary_placement_selection_range(self) -> float:
        # The ordinary Survival Touch block selector has a 6.7-block limit;
        # normal 2259 placements at 6.501 were independently confirmed in
        # the world and inventory. This is not a server placement guarantee.
        # Preserve the old 5.0 planning default for other modes/protocols.
        if (getattr(self, "_player_game_type", None) == "SURVIVAL"
                and getattr(self, "_protocol", None) in (2225, 2259)):
            return _touch_pick_range(GameType.SURVIVAL)
        return 5.0

    @property
    def ordinary_chest_selection_range(self) -> float:
        # Independently observed ordinary Survival chest use succeeded at
        # approximately 6.596 on 2225 and 6.032 on 2259. Use conservative
        # per-protocol planning budgets, not a claimed server maximum.
        if getattr(self, "_player_game_type", None) == "SURVIVAL":
            if getattr(self, "_protocol", None) == 2225:
                return 6.5
            if getattr(self, "_protocol", None) == 2259:
                return 6.0
        return 4.5

    def _sample_mining_face(self, position, *, encoded: bool = False, outline_at=None) -> MiningFaceResult:
        position = _mining_position(position)
        if self._closed or self.packets._reader_end_result()[0]:
            return MiningFaceResult("unknown", self.dimension_id, position)
        eye, _ = self.movement.raycast_pose
        if not self.movement._can_send_input:
            eye = None

        def check_sample(sample):
            point = tuple(cell + local for cell, local in zip(position, sample.click_pos, strict=True))
            _, status = self._encoded_mining_aim(eye, point, position, sample.face, outline_at=outline_at)
            return status

        return trace_mining_face(eye, position, dimension_id=self.dimension_id,
                                 max_distance=self._pick_range, outline_at=outline_at or self._outline_at,
                                 check_sample=check_sample if encoded else None)

    def _observed_positions_in_sphere(
        self, center: tuple[int, int, int], radius: int,
    ) -> Iterator[tuple[tuple[int, int, int], int]]:
        cx, cy, cz = center
        squared = radius * radius
        for sx, sy, sz in self._sub_chunks:
            lo_x, lo_y, lo_z = 16 * sx, 16 * sy, 16 * sz
            if lo_z > cz + radius or lo_z + 15 < cz - radius:
                continue
            for x in range(max(lo_x, cx - radius), min(lo_x + 15, cx + radius) + 1):
                cross_section = squared - (x - cx) ** 2
                span = isqrt(cross_section)
                for y in range(max(lo_y, cy - span), min(lo_y + 15, cy + span) + 1):
                    remaining = cross_section - (y - cy) ** 2
                    depth = isqrt(remaining)
                    for z in range(max(lo_z, cz - depth), min(lo_z + 15, cz + depth) + 1):
                        yield (x, y, z), squared - remaining + (z - cz) ** 2
        for x, y, z, layer in self._updates:
            if layer == 0 and (x >> 4, y >> 4, z >> 4) not in self._sub_chunks:
                distance = (x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2
                if distance <= squared:
                    yield (x, y, z), distance

    def find_blocks(
        self, names: str | int | Iterable[str] | Iterable[int] | None = None, *, radius: int, limit: int | None,
        predicate: Callable[[BlockMatch], bool | None] | None = None,
        center: tuple[float, float, float] | None = None,
    ) -> BlockSearchResult:
        if not isinstance(radius, int) or (limit is not None and not isinstance(limit, int)):
            raise TypeError("radius and limit must be integers")
        if radius < 0 or (limit is not None and limit < 0):
            raise ValueError("radius and limit cannot be negative")
        if predicate is not None and not callable(predicate):
            raise TypeError("predicate must be callable")
        wanted_names: set[str] = set()
        wanted_ids: set[int] = set()
        if names is None:
            if predicate is None:
                raise ValueError("a block name, runtime ID, or predicate is required")
        else:
            selectors = (names,) if isinstance(names, (str, int)) else names
            for selector in selectors:
                if isinstance(selector, str):
                    if not selector:
                        raise ValueError("block names cannot be empty")
                    wanted_names.add(selector if ":" in selector else f"minecraft:{selector}")
                elif isinstance(selector, int) and not isinstance(selector, bool):
                    if self.hashed_runtime_ids and -(1 << 31) <= selector < 0:
                        selector &= 0xFFFFFFFF
                    if not 0 <= selector <= 0xFFFFFFFF:
                        raise ValueError("block runtime ID is outside the session's 32-bit range")
                    wanted_ids.add(selector)
                else:
                    raise TypeError("block selectors must be names or integer runtime IDs")
            if wanted_names and wanted_ids:
                raise TypeError("block names and runtime IDs cannot be mixed")
            if not wanted_names and not wanted_ids:
                raise ValueError("at least one block name or runtime ID is required")
        if center is None:
            position = self.movement.position
            if position is None:
                raise RuntimeError("player position has not synchronized")
        else:
            from math import isfinite

            if len(center) != 3 or not all(isinstance(axis, int) or isfinite(axis) for axis in center):
                raise ValueError("center must contain three finite coordinates")
            position = center
        x, y, z = position
        origin = (floor(x), floor(y), floor(z))
        resolved = 0
        predicates_resolved = True

        def matches() -> Iterator[BlockMatch]:
            nonlocal resolved, predicates_resolved
            for cell, distance in self._observed_positions_in_sphere(origin, radius):
                observation = self.observed_block(cell)
                if observation is None:
                    continue
                runtime_id = observation.runtime_id
                if wanted_ids:
                    if runtime_id is None:
                        continue
                    if runtime_id not in wanted_ids:
                        resolved += 1
                        continue
                if observation.is_air:
                    name = "minecraft:air"
                else:
                    state = self._vanilla_state(runtime_id)
                    name = None if state is None else state.name
                if wanted_names and name is None:
                    continue
                resolved += 1
                if (wanted_names and name not in wanted_names) or (limit == 0 and predicate is None):
                    continue
                match = BlockMatch(cell, name, runtime_id, distance)
                if predicate is not None:
                    decision = predicate(match)
                    if decision is None:
                        predicates_resolved = False
                        continue
                    if decision is False:
                        continue
                    if decision is not True:
                        raise TypeError("predicate must return True, False, or None")
                if limit != 0:
                    yield match

        def rank(match: BlockMatch) -> tuple[int, int, int, int]:
            return match.distance_squared, *match.position

        ordered = sorted(matches(), key=rank) if not limit else nsmallest(limit, matches(), key=rank)
        complete = predicates_resolved and _sphere_is_covered(radius, resolved)
        return BlockSearchResult(origin, self.dimension_id, tuple(ordered), complete)

    def _wide_vein_neighbors(self, center: tuple[int, int, int], distance: int):
        """Share unread section masks across searches from the same seed."""
        cx, cy, cz = center
        sparse: dict[tuple[int, int, int], int] = {}
        for x, y, z, layer in self._updates:
            if layer == 0 and abs(x - cx) + abs(y - cy) + abs(z - cz) <= distance:
                key = (x >> 4, y >> 4, z >> 4)
                if key not in self._sub_chunks:
                    sparse[key] = sparse.get(key, 0) | _vein_bit(x, y, z)
        active = set(sparse)
        active.update(
            section for section in self._sub_chunks
            if sum(max((axis << 4) - coord, coord - (axis << 4) - 15, 0)
                   for axis, coord in zip(section, center)) <= distance
        )
        pending: dict[tuple[int, int, int], int] = {}
        seed_section = tuple(axis >> 4 for axis in center)
        seed_bit = _vein_bit(*center)

        def cells(low, high, check_coverage) -> Iterator[tuple[int, int, int] | None]:
            if check_coverage and any(
                (x, y, z) not in self._sub_chunks and (x, y, z) not in sparse
                for x, y, row in _vein_rows(center, distance, low, high, shift=4) for z in row
            ):
                check_coverage = False
                yield None
            key_volume = prod((upper >> 4) - (lower >> 4) + 1 for lower, upper in zip(low, high))
            if key_volume <= len(active):
                sections = (
                    (x, y, z) for x, y, row in _vein_rows(center, distance, low, high, shift=4) for z in row
                    if (x, y, z) in active
                )
            else:
                sections = iter(tuple(active))
            for section in sections:
                box = _vein_box_mask(section, low, high)
                if box == 0:
                    continue
                unread = pending.get(section)
                sx, sy, sz = origin = tuple(axis << 4 for axis in section)
                if unread is None:
                    end = sx + 15, sy + 15, sz + 15
                    unread = sum(
                        ((1 << (row.stop - row.start)) - 1) * _vein_bit(x, y, row.start)
                        for x, y, row in _vein_rows(center, distance, origin, end)
                    )
                    if section == seed_section:
                        unread &= ~seed_bit
                updates = sparse.get(section)
                if not check_coverage and updates is not None:
                    unread &= updates
                within = unread & box
                unread ^= within
                if unread:
                    pending[section] = unread
                else:
                    active.remove(section)
                    pending.pop(section, None)
                if updates is not None:
                    described = within & updates
                    if check_coverage and described != within:
                        check_coverage = False
                        yield None
                    within = described
                # Clear each observed position as it enters the shared search.
                while within:
                    bit = within & -within
                    index = bit.bit_length() - 1
                    yield (sx + (index >> 8), sy + (index >> 4 & 15), sz + (index & 15))
                    within ^= bit

        return cells

    def find_block_vein(
        self, position: tuple[int, int, int], *, max_blocks: int, max_distance: int, flood_radius: int,
    ) -> BlockSearchResult:
        if not isinstance(position, (tuple, list)) or len(position) != 3 or any(type(axis) is not int for axis in position):
            raise ValueError("expected three integer block coordinates")
        if any(type(value) is not int for value in (max_blocks, max_distance, flood_radius)):
            raise TypeError("max_blocks, max_distance and flood_radius must be integers")
        if min(max_blocks, max_distance, flood_radius) < 0:
            raise ValueError("max_blocks, max_distance and flood_radius cannot be negative")
        position = tuple(position)
        dimension = self.dimension_id
        sections = self._section_range(dimension)
        if sections is not None and not sections[0] <= (position[1] >> 4) < sections[1]:
            return BlockSearchResult(position, dimension, (), True)
        seed = self.observed_block(position)
        if seed is not None and seed.is_air is True:
            return BlockSearchResult(position, dimension, (), True)
        state = None if seed is None else self._vanilla_state(seed.runtime_id)
        if state is None or max_blocks == 0:
            return BlockSearchResult(position, dimension, (), False)

        cx, cy, cz = position
        min_y, max_y = ((cy - max_distance, cy + max_distance) if sections is None
                        else (16 * sections[0], 16 * sections[1] - 1))
        name = state.name
        matches = [BlockMatch(position, name, seed.runtime_id, 0)]
        if max_distance == 0 or flood_radius == 0:
            return BlockSearchResult(position, dimension, tuple(matches), True)
        seen = {position}
        complete = True
        width = 2 * min(flood_radius, max_distance) + 1
        volume = width * width * min(width, max_y - min_y + 1)
        wide_cells = self._wide_vein_neighbors(position, max_distance) if volume > 16**3 else None

        # Appending to the list adds the next breadth-first candidates.
        for current in matches:
            x, y, z = current.position
            low = (max(cx - max_distance, x - flood_radius),
                   max(cy - max_distance, y - flood_radius, min_y),
                   max(cz - max_distance, z - flood_radius))
            high = (min(cx + max_distance, x + flood_radius),
                    min(cy + max_distance, y + flood_radius, max_y),
                    min(cz + max_distance, z + flood_radius))
            if wide_cells is not None:
                cells = wide_cells(low, high, complete)
            else:
                cells = ((px, py, pz) for px, py, row in _vein_rows(position, max_distance, low, high) for pz in row)

            def neighbors() -> Iterator[BlockMatch]:
                nonlocal complete
                for cell in cells:
                    observation = None if cell is None else self.observed_block(cell)
                    if observation is None:
                        complete = False
                        continue
                    if observation.is_air is True:
                        continue
                    known = self._vanilla_state(observation.runtime_id)
                    if known is None:
                        complete = False
                        continue
                    if known.name == name and cell not in seen:
                        squared = (cell[0] - cx)**2 + (cell[1] - cy)**2 + (cell[2] - cz)**2
                        yield BlockMatch(cell, name, observation.runtime_id, squared)

            available = max_blocks - len(matches)
            candidates: Iterable[BlockMatch] = neighbors()
            if wide_cells is not None and available:
                candidates = nsmallest(available + 1, candidates, key=lambda match: match.position)
            for candidate in candidates:
                if len(matches) == max_blocks:
                    return BlockSearchResult(position, dimension, tuple(matches), False)
                matches.append(candidate)
                seen.add(candidate.position)
            if flood_radius >= max_distance:
                break  # The seed already covered every eligible coordinate.
            if not complete and len(matches) == max_blocks:
                break
        return BlockSearchResult(position, dimension, tuple(matches), complete)

    def _stance_air(self, observation: BlockObservation | None) -> bool | None:
        if observation is None or observation.is_air is None:
            return None
        if observation.is_air:
            return True
        return False if self._vanilla_state(observation.runtime_id) is not None else None

    def _navigation_dig_target(
        self, position: tuple[int, int, int],
    ) -> tuple[VanillaBlockState, tuple[BlockObservation, ...]] | None:
        block = self.observed_block(position)
        state = None if block is None or block.is_air is not False else self._vanilla_state(block.runtime_id)
        if (state is None or state.mining_rule is None or state.name in _NAVIGATION_DIG_CONTAINERS
                or state.name.endswith((":chest", "_chest", "_shulker_box"))):
            return None
        if state.name in _WOOD_DOOR_OUTLINE_NAMES and not self._custom_blocks:
            # A known primary pair can still be a prospective dig while its liquid layers are missing.
            pair = self._paired_wood_door_properties(position, state.name, block.runtime_id)
            if pair is None:
                return None
            other_position, _, _ = pair
            other = self.observed_block(other_position)
            assert other is not None
            return state, (block, other) if position[1] < other_position[1] else (other, block)
        # These partial shapes have exact selection boxes and can be removed by a single block update.
        if state.unit_cube or (state.outline and not state.unresolved_overhang
                               and state.name.endswith(("_slab", ":fence_gate", "_fence_gate"))):
            return state, (block,)
        return None

    def _navigation_door_outline_at(self, position: tuple[int, int, int]) -> OutlineObservation:
        return self._public_raycast_outline_at(position, include_plant_outlines=False)

    def _navigation_dig_clearance(self, position: tuple[int, int, int]) -> bool | None:
        """Check for flow into the break and for a falling block directly above."""
        x, y, z = position
        unknown = False
        for dx, dy, dz in _DIG_FLOW_OFFSETS:
            adjacent = (x + dx, y + dy, z + dz)
            for layer in (0, 1):
                block = self.observed_block(adjacent, layer=layer)
                if block is not None and block.is_air is True:
                    continue
                state = None if block is None else self._vanilla_state(block.runtime_id)
                if state is None:
                    unknown = True
                elif state.name in _ORDINARY_FLUID_BLOCKS or (
                        dy == 1 and layer == 0 and _is_falling_block(state.name)):
                    return False
        return None if unknown else True

    def _water_contact(self, eye: tuple[float, float, float]) -> bool | None:
        """Find observed water in the center column of the standing player span."""
        x, y, z = eye
        unknown = False
        for block_y in range(floor(y - 1.62 + 0.01), floor(y) + 1):
            for layer in (0, 1):
                block = self.observed_block((floor(x), block_y, floor(z)), layer=layer)
                if block is not None and block.is_air is True:
                    continue
                state = None if block is None else self._vanilla_state(block.runtime_id)
                if state is None:
                    unknown = True
                elif state.name in ("minecraft:water", "minecraft:flowing_water"):
                    return True
        return None if unknown else False

    def _stance_clearance(
        self, position: tuple[int, int, int], *, allow_vegetation: bool = False, headroom: bool = False,
    ) -> bool | None:
        block = self.observed_block(position)
        body = None if block is None else block.is_air
        if body is False:
            state = self._vanilla_state(block.runtime_id)
            if state is None or (self._protocol==2259 and state.collision_boxes is None):
                body = None
            elif state.name == "minecraft:snow_layer":
                body = state.collision_boxes == ()
            elif (headroom and not self._custom_blocks
                  and (state.collision_boxes == () or state.dry_collision_boxes == ())):
                shapes = self._static_traversal_shapes(position)
                body = shapes if shapes is None or shapes is False else not shapes[1]
            elif allow_vegetation and self._protocol==2259:
                # Only a matching known general empty collision is usable;
                # historical thin-cover traversal calibration is version-local.
                body = state.collision_boxes == () and not state.unsafe_support
            elif allow_vegetation:
                body = state.name in (
                    "minecraft:dandelion", "minecraft:fern", "minecraft:short_grass", "minecraft:wildflowers",
                )
                # A button or open gate with empty collision shares its dry supporting surface.
                if state.collision_boxes == () and state.name.endswith(("_button", "fence_gate")):
                    x, y, z = position
                    body = self._stance_air(self.observed_block((x, y - 1, z), layer=1))
                # Stock walking crossed these ground covers without stepping up.
                if state.name in (
                    "minecraft:allium", "minecraft:azure_bluet", "minecraft:blue_orchid",
                    "minecraft:brown_mushroom", "minecraft:bush", "minecraft:cornflower",
                    "minecraft:crimson_fungus", "minecraft:crimson_roots", "minecraft:deadbush",
                    "minecraft:firefly_bush", "minecraft:leaf_litter", "minecraft:lily_of_the_valley",
                    "minecraft:nether_sprouts", "minecraft:oxeye_daisy", "minecraft:pink_petals",
                    "minecraft:poppy", "minecraft:red_mushroom", "minecraft:red_tulip",
                    "minecraft:short_dry_grass", "minecraft:torchflower", "minecraft:warped_fungus",
                    "minecraft:warped_roots",
                ):
                    x, y, z = position
                    body = self._stance_air(self.observed_block((x, y - 1, z), layer=1))
        extra = self._stance_air(self.observed_block(position, layer=1))
        if body is False or extra is False:
            return False
        return True if body is True and extra is True else None

    def _door(self, cell: tuple[int, int, int]) -> bool:
        block = self.observed_block(cell)
        state = None if block is None else self._vanilla_state(block.runtime_id)
        return state is not None and state.name.endswith("_door")

    def _open_door_panel(self, cell: tuple[int, int, int]) -> tuple[int, bool] | Literal[False] | None:
        if self._protocol == 2259 and not self._can_read_block_state():
            return None
        x, y, z = cell
        parts = []
        lower_name = None
        for height in (0, 1):
            half = (x, y + height, z)
            block = self.observed_block(half)
            extra = self._stance_air(self.observed_block(half, layer=1))
            if extra is False or (block is not None and block.is_air is True):
                return False
            state = None if block is None else self._vanilla_state(block.runtime_id)
            if state is None:
                return None
            if (not state.name.endswith("_door") or (height and state.name != lower_name)
                    or (self._protocol == 2259 and state.name not in _WOOD_DOOR_OUTLINE_NAMES)):
                return False
            if height == 0:
                lower_name = state.name
            props = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
            if props["upper_block_bit"] != height or (height == 0 and not props["open_bit"]):
                return False
            if (self._protocol == 2259 and height
                    and (props["open_bit"] != parts[0]["open_bit"]
                         or props["minecraft:cardinal_direction"] != parts[0]["minecraft:cardinal_direction"])):
                return None
            if extra is None:
                return None
            parts.append(props)
        # The lower half supplies facing/open; only the upper half supplies the effective hinge.
        facing = parts[0]["minecraft:cardinal_direction"]
        axis = 0 if facing in ("east", "west") else 2
        low_side = (facing in ("east", "south")) != bool(parts[1]["door_hinge_bit"])
        return axis, low_side

    def _door_walk_support(self, cell: tuple[int, int, int]) -> bool | None:
        x, y, z = cell
        return self._dry_full_support((x, y - 1, z), ordinary_friction=True)

    def _wood_pressure_plate(self, cell):
        if self._protocol != 2225 or self._custom_blocks:
            return None
        state = self.observed_block_state(cell)
        if (state is not None and state.name in _WOOD_PRESSURE_PLATE_NAMES
                and self._stance_air(self.observed_block(cell, layer=1)) is True):
            return state
        return None

    def _flight_collision_boxes(
        self, state: VanillaBlockState, runtime_id: int,
    ) -> tuple[tuple[float, ...], ...] | None:
        name = state.name
        if self._protocol==2259:
            return state.collision_boxes
        if state.unit_cube:
            return ((0, 0, 0, 1, 1, 1),)
        if name.endswith("_slab") and state.outline is not None:
            return (state.outline,)
        if name == "minecraft:border_block":
            return ((0, 0, 0, 1, 1.5, 1),)
        if name.endswith("_wall") and state.outline is not None:
            # Bedrock wall collision shares the exported X/Z outline bounds.
            min_x, _, min_z, max_x, _, max_z = state.outline
            return ((min_x, 0, min_z, max_x, 1.5, max_z),)
        if not (name == "minecraft:pitcher_crop" or name.endswith(("_fence", "fence_gate"))):
            return None

        properties = _vanilla_state_properties(name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)

        if name == "minecraft:pitcher_crop":
            if properties["upper_block_bit"]:
                return ()
            edge, height = (0.3125, 0.1875) if properties["growth"] == 0 else (0.1875, 0.3125)
            return ((edge, -0.0625, edge, 1 - edge, height, 1 - edge),)
        if name.endswith("_fence"):
            # The collision is the union of the two arms, which can leave corner gaps.
            west, east, north, south = (
                properties[f"minecraft:connection_{direction}"]
                for direction in ("west", "east", "north", "south")
            )
            return (
                (0 if west else 0.375, 0, 0.375, 1 if east else 0.625, 1.5, 0.625),
                (0.375, 0, 0 if north else 0.375, 0.625, 1.5, 1 if south else 0.625),
            )
        if properties["open_bit"]:
            return ()
        if properties["minecraft:cardinal_direction"] in ("north", "south"):
            return ((0, 0, 0.375, 1, 1.5, 0.625),)
        return ((0.375, 0, 0, 0.625, 1.5, 1),)

    def _flight_clearance(
        self, start: tuple[float, float, float], end: tuple[float, float, float], *, swept_bounds: bool = False,
    ) -> bool | None:
        """Check a swept 0.6 by 1.8 standing body against observed terrain."""
        low = (-0.3, 0.0, -0.3)
        high = (0.3, 1.8, 0.3)
        delta = tuple(b - a for a, b in zip(start, end))
        if swept_bounds:
            # Include both possible orders of vertical and horizontal motion.
            low = tuple(bound + min(0., shift) for bound, shift in zip(low, delta))
            high = tuple(bound + max(0., shift) for bound, shift in zip(high, delta))
            end = start
            delta = (0., 0., 0.)
        # Ignore surface contact and float32 round-off at the feet.
        epsilon = 0.0001

        def interval(axis, minimum, maximum):
            a, d = start[axis], delta[axis]
            enter = minimum - high[axis] + epsilon
            leave = maximum - low[axis] - epsilon
            if d == 0:
                return (0.0, 1.0) if enter < a < leave else (1.0, 0.0)
            return sorted(((enter - a) / d, (leave - a) / d))

        def intersects(x, y, z, box):
            x0, x1 = interval(0, x + box[0], x + box[3])
            y0, y1 = interval(1, y + box[1], y + box[4])
            z0, z1 = interval(2, z + box[2], z + box[5])
            return max(0.0, x0, y0, z0) < min(1.0, x1, y1, z1)

        # The 2225 collision export reaches 0.5 above a block and 1/16 below it,
        # with no static shapes reaching outside X/Z. Use this to find candidate cells.
        axes = []
        for axis, (overhang_min, overhang_max) in enumerate(((0, 1), (-0.0625, 1.5), (0, 1))):
            intervals = []
            a, b = start[axis], end[axis]
            first = floor(min(a, b) + low[axis] + 1 - overhang_max)
            last = floor(max(a, b) + high[axis] - overhang_min)
            for cell in range(first, last + 1):
                t0, t1 = interval(axis, cell + overhang_min, cell + overhang_max)
                if max(0.0, t0) < min(1.0, t1):
                    intervals.append((cell, t0, t1))
            axes.append(intervals)

        unit_box = (0, 0, 0, 1, 1, 1)
        known = True
        for x, x0, x1 in axes[0]:
            for y, y0, y1 in axes[1]:
                for z, z0, z1 in axes[2]:
                    if max(0.0, x0, y0, z0) >= min(1.0, x1, y1, z1):
                        continue
                    for layer in (0, 1):
                        block = self.observed_block((x, y, z), layer=layer)
                        if block is not None and block.is_air is True:
                            continue
                        runtime_id = None if block is None else block.runtime_id
                        if runtime_id is None:
                            known = False
                            continue
                        state = self._vanilla_state(runtime_id)
                        if state is None or state.piston_face is not None or state.name in (
                            "minecraft:moving_block", "minecraft:piston_arm_collision",
                            "minecraft:sticky_piston_arm_collision",
                        ) or state.name.endswith("_shulker_box"):
                            known = False
                            continue
                        boxes = self._flight_collision_boxes(state, runtime_id)
                        if boxes is None and layer == 0 and state.name == "minecraft:glass_pane":
                            boxes = self.observed_block_collision_boxes((x, y, z))
                        if boxes is None:
                            # Unresolved effects and in-cell shapes (such as fluids or doors).
                            if intersects(x, y, z, unit_box):
                                known = False
                        elif any(intersects(x, y, z, box) for box in boxes):
                            return False
        return True if known else None

    def _overhangs_water(self, feet: tuple[float, float, float]) -> bool:
        x, y, z = feet
        level = round(y)
        if abs(y - level) > _POSE_TOLERANCE:
            return False
        w = _PLAYER_HALF_WIDTH
        for a, b in product(range(floor(x - w), ceil(x + w)), range(floor(z - w), ceil(z + w))):
            block = self.observed_block((a, level - 1, b))
            state = None if block is None else self._vanilla_state(block.runtime_id)
            if state is not None and state.name in ("minecraft:water", "minecraft:flowing_water"):
                return True
        return False

    def _level_walk_clearance(
        self, start: tuple[float, float, float], end: tuple[float, float, float], *, shore=False,
    ) -> bool | None:
        """Prove continuous dry support and clearance for both horizontal collision orders."""
        feet_y = start[1]
        head_y = feet_y + 1.8
        dx, dz = end[0] - start[0], end[2] - start[2]
        diagonal = abs(dx) > _EPSILON and abs(dz) > _EPSILON
        if shore and diagonal:
            return False

        def horizontal_overlap(axis, low, high):
            a, b = start[axis], end[axis]
            low -= _PLAYER_HALF_WIDTH - _EPSILON
            high += _PLAYER_HALF_WIDTH - _EPSILON
            if a == b:
                return (float("-inf"), float("inf")) if low < a < high else (1.0, 0.0)
            enter, leave = (low - a) / (b - a), (high - a) / (b - a)
            return min(enter, leave), max(enter, leave)

        def footprint(x, min_x, max_x, z, min_z, max_z):
            x0, x1 = horizontal_overlap(0, x + min_x, x + max_x)
            z0, z1 = horizontal_overlap(2, z + min_z, z + max_z)
            return max(x0, z0), min(x1, z1)

        columns, rows = (range(floor(min(start[axis], end[axis]) - _PLAYER_HALF_WIDTH),
                               ceil(max(start[axis], end[axis]) + _PLAYER_HALF_WIDTH))
                         for axis in (0, 2))
        # Include shapes that extend above or below their owning cell.
        layers = range(floor(feet_y - 0.5 - _POSE_TOLERANCE), ceil(head_y + 0.0625))
        support = []
        shore_support = []
        water = []
        blockers = []
        unknown = False
        for x, z in product(columns, rows):
            enter, leave = footprint(x, 0, 1, z, 0, 1)
            # An axis leg can reach columns outside the straight-line sweep.
            if not diagonal and max(enter, 0) >= min(leave, 1):
                continue
            for y in layers:
                cell = x, y, z
                extra = self._stance_air(self.observed_block(cell, layer=1))
                if extra is False:
                    return False
                unknown |= extra is None
                block = self.observed_block(cell)
                if block is not None and block.is_air is True:
                    continue
                state = None if block is None else self._vanilla_state(block.runtime_id)
                if state is None:
                    unknown = True
                    continue
                if state.name in _ORDINARY_FLUID_BLOCKS:
                    if (shore and state.name == "minecraft:water" and y + 1 <= feet_y + _POSE_TOLERANCE
                            and _vanilla_state_properties(state.name, block.runtime_id,
                                                          hashed=self.hashed_runtime_ids, protocol=self._protocol) == {"liquid_depth": 0}):
                        water.append((x, x + 1, z, z + 1))
                        continue
                    return False
                boxes = self.observed_block_collision_boxes(cell)
                if boxes is None and state.unit_cube and not state.unresolved_overhang:
                    boxes = (_UNIT_BOX,)
                # A verified dry collision can resolve body clearance independently of the selection outline.
                verified_door_panel = (
                    self._protocol == 2259 and state.name in _WOOD_DOOR_OUTLINE_NAMES and boxes is not None
                )
                if boxes is None or (state.unresolved_overhang and state.dry_collision_boxes is None
                                     and not verified_door_panel):
                    unknown = True
                    continue
                for x0, y0, z0, x1, y1, z1 in boxes:
                    enter, leave = footprint(x, x0, x1, z, z0, z1)
                    sweeps_box = max(enter, 0) < min(leave, 1)
                    top = y + y1
                    if top > feet_y + _POSE_TOLERANCE and y + y0 < head_y - _POSE_TOLERANCE:
                        if sweeps_box:
                            return False
                        if diagonal:
                            blockers.append(((x + x0, y + y0, z + z0, x + x1, top, z + z1), False))
                    if sweeps_box and abs(top - feet_y) <= _POSE_TOLERANCE:
                        if state.unsafe_support:
                            return False
                        if shore and (state.name == "minecraft:soul_soil"
                                      or state.friction != 0.6 and state.name != "minecraft:ice"):
                            return False
                        if state.name == "minecraft:snow_layer":
                            backing = self._snow_layer_support(cell)
                            if backing is not True:
                                unknown |= backing is None
                                continue
                        support.append((enter, leave))
                        if shore:
                            shore_support.append((x + x0, x + x1, z + z0, z + z1))

        if blockers:
            x, _, z = start
            w = _PLAYER_HALF_WIDTH
            body = (x - w, feet_y, z - w, x + w, head_y, z + w)
            if _slide(body, tuple(blockers), dx, dz) != (dx, dz):
                return False

        # The overlap intervals are open. Touching edges alone cannot support a foot.
        covered = 0.0
        for enter, leave in sorted(support):
            if enter >= covered:
                break
            covered = max(covered, leave)
            if covered > 1:
                if unknown:
                    return None
                return not shore or self._shore_coverage_increases(start, end, shore_support, water)
        return None if unknown else False

    @staticmethod
    def _shore_coverage_increases(start, end, support, water) -> bool:
        # On a cardinal sweep the clipped areas are piecewise linear. Split
        # where a foot edge crosses a box edge and compare the exact union areas.
        w = _PLAYER_HALF_WIDTH
        axis = 0 if abs(end[0] - start[0]) > _EPSILON else 2
        delta = end[axis] - start[axis]
        if abs(delta) <= _EPSILON:
            return True
        boundaries = {0., 1.}
        for rect in (*support, *water):
            for edge in rect[axis:axis + 2]:
                for center in (edge - w, edge + w):
                    t = (center - start[axis]) / delta
                    if 0 < t < 1:
                        boundaries.add(t)

        def coverage(rectangles, x, z):
            clipped = []
            for a, b, c, d in rectangles:
                left, right, near, far = max(a, x - w), min(b, x + w), max(c, z - w), min(d, z + w)
                if left < right and near < far:
                    clipped.append((left, right, near, far))
            edges = sorted({x for a, b, _, _ in clipped for x in (a, b)})
            area = 0.
            for a, b in zip(edges, edges[1:]):
                end_z = float("-inf")
                for near, far in sorted((c, d) for left, right, c, d in clipped if left <= a and right >= b):
                    if far > end_z:
                        area += (b - a) * (far - max(near, end_z))
                        end_z = far
            return area

        previous_support, previous_water = 0., float("inf")
        for t in sorted(boundaries):
            x = start[0] + t * (end[0] - start[0])
            z = start[2] + t * (end[2] - start[2])
            dry, wet = coverage(support, x, z), coverage(water, x, z)
            if dry < previous_support - _EPSILON or wet > previous_water + _EPSILON:
                return False
            previous_support, previous_water = dry, wet
        return True

    def _level_walk_alignment_offsets(
        self, start: tuple[float, float, float], end: tuple[float, float, float],
    ) -> tuple[tuple[float, ...], tuple[float, ...]]:
        """Sample between collision and support boundaries within the starting column."""
        feet_y = start[1]
        source = floor(start[0]), floor(start[2])
        target = floor(end[0]), floor(end[2])
        bounds = tuple({float(cell), float(cell + 1)} for cell in source)
        columns, rows = (range(min(a, b) - 1, max(a, b) + 2) for a, b in zip(source, target))
        layers = range(floor(feet_y - 0.5 - _POSE_TOLERANCE), ceil(feet_y + 1.8 + 0.0625))
        for cell in product(columns, layers, rows):
            boxes = self.observed_block_collision_boxes(cell)
            if boxes is None and self._has_full_collision(cell):
                boxes = (_UNIT_BOX,)
            for box in boxes or ():
                if cell[1] + box[4] < feet_y - _POSE_TOLERANCE or cell[1] + box[1] >= feet_y + 1.8:
                    continue
                for axis, lower, values in zip((0, 2), source, bounds):
                    left = cell[axis] + box[axis] - _PLAYER_HALF_WIDTH
                    right = cell[axis] + box[axis + 3] + _PLAYER_HALF_WIDTH
                    values.update(value for value in (left, right) if lower < value < lower + 1)

        def midpoints(axis, values):
            ordered = sorted(values)
            return tuple(sorted(((a + b) / 2 for a, b in zip(ordered, ordered[1:])),
                                key=lambda value: abs(value - start[axis])))

        return midpoints(0, bounds[0]), midpoints(2, bounds[1])

    def _has_full_collision(self, position: tuple[int, int, int]) -> bool:
        block = self.observed_block(position)
        state = None if block is None else self._vanilla_state(block.runtime_id)
        return state is not None and state.unit_cube

    def _stationary_jump_terrain(
        self, launch: tuple[float, float, float], predicted: tuple[float, float, float],
    ) -> bool:
        x, eye_y, z = launch
        feet_y = eye_y - 1.62
        floor_y = round(feet_y) - 1
        if abs(feet_y - (floor_y + 1)) > .0001:
            return False
        for a in range(floor(x - .3), floor(x + .3) + 1):
            for b in range(floor(z - .3), floor(z + .3) + 1):
                floor_cell = (a, floor_y, b)
                if (not self._has_full_collision(floor_cell) or self._stance_support(floor_cell) is not True
                        or self._stance_air(self.observed_block(floor_cell, layer=1)) is not True):
                    return False
        return self._flight_clearance((x, feet_y, z), (predicted[0], predicted[1] - 1.62, predicted[2])) is True

    def _watch_stationary_jump_terrain(
        self, launch: tuple[float, float, float], swept_to: Callable[[], tuple[float, float, float]],
        invalidate: Callable[[], None],
    ) -> Callable[[], None]:
        x, eye_y, z = launch
        low_x, high_x = floor(x - .3), floor(x + .3)
        low_z, high_z = floor(z - .3), floor(z + .3)
        floor_y = round(eye_y - 1.62) - 1

        def check_region(x0, y0, z0, x1, y1, z1):
            end = swept_to()
            # Include shapes that extend 1/16 below their block in the clearance query.
            high_y = floor(end[1] - 1.62 + 1.8 + 1 / 16)
            if (x0 <= high_x and x1 >= low_x and z0 <= high_z and z1 >= low_z
                    and y0 <= high_y and y1 >= floor_y and not self._stationary_jump_terrain(launch, end)):
                invalidate()

        def on_block(change):
            position = change.after.position
            check_region(*position, *position)

        def on_section(key):
            x, y, z = (axis << 4 for axis in key)
            check_region(x, y, z, x + 15, y + 15, z + 15)

        def on_unload(invalidated):
            if any(invalidated(column) for column in columns):
                invalidate()

        columns = tuple((x, z) for x in range(low_x >> 4, (high_x >> 4) + 1)
                        for z in range(low_z >> 4, (high_z >> 4) + 1))
        stop_blocks = self.subscribe_block_changes(on_block)
        # A replacement or a sparse-only unload may not change published coverage.
        self._stationary_jump_section_observer = on_section
        self._stationary_jump_unload_observer = on_unload

        def stop() -> None:
            stop_blocks()
            if self._stationary_jump_section_observer is on_section:
                self._stationary_jump_section_observer = None
                self._stationary_jump_unload_observer = None

        return stop

    def _stance_support(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.observed_block(position)
        if floor is not None and floor.is_air is True:
            return False
        support = None if floor is None else self._vanilla_state(floor.runtime_id)
        if support is None or (self._protocol==2259 and support.collision_boxes is None):
            return None
        if support.unit_cube:
            if self._protocol == 2259 and support.dry_collision_boxes == (_UNIT_BOX,):
                return self._stance_air(self.observed_block(position, layer=1))
            return not support.unsafe_support
        # A dry upper slab has the same standing plane as a full cube.
        if support.name.endswith("_slab") and support.outline == (0, 0.5, 0, 1, 1, 1):
            return self._stance_air(self.observed_block(position, layer=1))
        return False

    def _snow_layer_support(self, position: tuple[int, int, int]) -> bool | None:
        # Snow can remain visible while an update removing its foundation arrives.
        x, y, z = position
        below = x, y - 1, z
        support = self._stance_support(below)
        dry = self._stance_air(self.observed_block(below, layer=1))
        if support is False or dry is False:
            return False
        return None if support is None or dry is None else True

    def _placement_support(self, position: tuple[int, int, int]) -> bool | None:
        main = self.observed_block(position)
        extra = self.observed_block(position, layer=1)
        if (main is not None and main.is_air is True) or (extra is not None and extra.is_air is False):
            return False
        state = None if main is None else self._vanilla_state(main.runtime_id)
        if self._protocol==2259 and state is not None and state.collision_boxes is None:
            return None
        if state is not None and (not state.unit_cube or state.outline not in (None, _UNIT_BOX)):
            return False
        if state is None or state.outline is None or extra is None or extra.is_air is None:
            return None
        return True

    def _navigation_support_state(self, name: str, *, ordinary_friction: bool = False) -> BlockState | None:
        if self._protocol not in (2225,2259) or _is_falling_block(name):
            return None
        if self._protocol == 2259:
            if not self._can_read_block_state():
                return None
            ids = _hashes_for_name(name, protocol=2259)
            if not ids:return None
        else:
            _, by_name, hashes, *_ = _state_lookup()
            entry = by_name.get(name)
            if entry is None:
                return None
            first, layout = entry
            stop = first + prod(len(values) for _, _, values in layout)
            ids = hashes[first:stop] if self.hashed_runtime_ids else range(first, stop)
        sample = self._vanilla_state(ids[0])
        if sample is None or ordinary_friction and (sample.friction != 0.6 or name == "minecraft:soul_soil"):
            return None
        # The inventory identifies the block family. The server may select a
        # different property state at the click, so every state must give the
        # standing graph the same full cube and friction as this sample.
        for state_id in ids:
            state = self._vanilla_state(state_id)
            if (state is None or state.name != name or not state.unit_cube
                    or state.unsafe_support or state.unresolved_overhang or state.outline != _UNIT_BOX
                    or state.collision_boxes != (_UNIT_BOX,) or state.dry_collision_boxes not in (None, (_UNIT_BOX,))
                    or state.friction != sample.friction):
                return None
        return self.block_state_by_id(ids[0])

    def _flat_stance(self, position: tuple[int, int, int], *, allow_vegetation: bool = False) -> bool | None:
        """Classify a standing column, with optional vegetation in the primary feet layer."""
        x, y, z = position
        support = self._stance_support((x, y - 1, z))
        if support is False:
            return False

        known = support is True
        for height in (0, 1):
            clear = self._stance_clearance((x, y + height, z), allow_vegetation=not height and allow_vegetation,
                                           headroom=height == 1)
            if clear is False:
                return False
            known = known and clear is True
        return True if known else None

    def _descent_landing(self, position: tuple[int, int, int], *, runout: bool = False) -> bool | None:
        """Check the standing column and the head space while crossing above it."""
        x, y, z = position
        standing = self._flat_stance(position)
        if runout and standing is False:
            # A dry vanilla fern can be walked through after landing.
            feet = self.observed_block(position)
            state = None if feet is None else self._vanilla_state(feet.runtime_id)
            if state is not None and state.name == "minecraft:fern":
                standing = self._flat_stance(position, allow_vegetation=True)
        overhead = self._stance_clearance((x, y + 2, z))
        if standing is False or overhead is False:
            return False
        return True if standing is True and overhead is True else None

    def _short_descent(self, source, landing, buffer, *, path_landing=False) -> bool | None:
        # Limit the low-speed approach to the ordinary dry grass surface on
        # which its acceleration and braking have been measured.
        if path_landing:
            lx, ly, lz = landing
            required = [self._dry_grass_path_stance(landing),
                        self._stance_clearance((lx, ly + 2, lz)),
                        self._descent_landing(buffer)]
        else:
            required = [self._descent_landing(landing)]
        required.append(self._flat_stance(source))
        # The bounded descent stops before this column. Admit dry masonry
        # only when its geometry stays inside the cell, outside that sweep.
        covered_floor = None
        masonry_below = True
        x, y, z = buffer
        for height in range(y, y + 3):
            cell = (x, height, z)
            block = self.observed_block(cell)
            primary = self._stance_air(block)
            masonry = None if primary is None else False
            if primary is False:
                state = self._vanilla_state(block.runtime_id)
                solid = (state.unit_cube and state.outline == _UNIT_BOX
                         and not state.unsafe_support and not state.unresolved_overhang)
                masonry = solid and state.plain_masonry
                # A floating obstruction is not a wall rooted at the runout foot.
                primary = (masonry_below if masonry else
                           (height == y and state.name == "minecraft:leaf_litter"
                            and not state.unsafe_support and not state.unresolved_overhang)
                           or (height == y + 2 and solid and state.name == "minecraft:birch_leaves"))
            required.extend((primary, self._stance_air(self.observed_block(cell, layer=1))))
            if height == y:
                covered_floor = masonry
            if masonry_below is not False and masonry is not True:
                masonry_below = masonry
        for x, y, z in (source, landing, buffer):
            floor = (x, y - 1, z)
            block = self.observed_block(floor)
            state = None if block is None else self._vanilla_state(block.runtime_id)
            floor_ok = None
            if block is not None and block.is_air is True:
                floor_ok = False
            elif state is not None:
                floor_ok = state.unit_cube and state.outline == _UNIT_BOX and not state.unsafe_support
                if floor_ok and state.name != "minecraft:grass_block":
                    # The masonry wall keeps the player off the covered floor.
                    floor_ok = (covered_floor if (x, y, z) == buffer
                                and state.name in ("minecraft:dirt", "minecraft:stone") else False)
            if path_landing and (x, y, z) == landing:
                floor_ok = self._dry_grass_path_stance(landing)
            elif ((x, y, z) == buffer and state is not None
                    and state.name == "minecraft:grass_path"):
                # The bounded coast never puts the body over this lower surface.
                floor_ok = self._dry_grass_path_stance(buffer)
            required.extend((floor_ok, self._stance_air(self.observed_block(floor, layer=1))))
        if False in required:
            return False
        return True if all(required) else None

    def _walking_carpet(self, cell: tuple[int, int, int]) -> bool:
        block = self.observed_block(cell)
        state = None if block is None else self._vanilla_state(block.runtime_id)
        if state is None:
            return False
        if self._protocol==2259:
            return (state.name.endswith("_carpet") and not state.unsafe_support
                    and state.collision_boxes == ((0, 0, 0, 1, 1 / 16, 1),))
        if state.name == "minecraft:moss_carpet":
            return True
        if state.name != "minecraft:pale_moss_carpet":
            return (state.name.endswith("_carpet")
                    and state.collision_boxes == ((0, 0, 0, 1, 1 / 16, 1),))
        properties = _vanilla_state_properties(state.name, block.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        sides = tuple(properties[f"pale_moss_carpet_side_{side}"]
                      for side in ("north", "east", "south", "west"))
        return properties["upper_block_bit"] == 0 and "tall" not in sides and sides.count("short") <= 1

    def _carpet_walk_stance(self, cell: tuple[int, int, int], *, allow_path: bool = False) -> bool | None:
        """Check a carpet stance or the dry floor next to it."""
        x, y, z = cell
        floor = (x, y - 1, z)
        block = self.observed_block(floor)
        state = None if block is None else self._vanilla_state(block.runtime_id)
        if allow_path and state is not None and state.name == "minecraft:grass_path":
            return self._dry_grass_path_stance(cell)
        required = (self._dry_full_support(floor, ordinary_friction=True),
                    self._stance_air(self.observed_block(cell, layer=1)),
                    self._stance_clearance((x, y + 1, z)))
        if not self._walking_carpet(cell):
            required += (self._stance_clearance(cell, allow_vegetation=True),)
        if False in required:
            return False
        return True if all(required) else None

    def _dry_grass_path_stance(self, position: tuple[int, int, int]) -> bool | None:
        x, y, z = position
        floor = (x, y - 1, z)
        block = self.observed_block(floor)
        if block is None:
            return None
        state = self._vanilla_state(block.runtime_id)
        if (state is None or state.name != "minecraft:grass_path"
                or state.outline != (0, 0, 0, 1, 15 / 16, 1)
                or (self._protocol==2259 and state.collision_boxes != ((0,0,0,1,15/16,1),))):
            return False
        clearance = (self._stance_air(self.observed_block(floor, layer=1)),
                     self._stance_clearance(position), self._stance_clearance((x, y + 1, z)))
        if False in clearance:
            return False
        return True if all(clearance) else None

    def _ascent_low_roof(self, ceiling: tuple[int, int, int]) -> bool | None:
        block = self.observed_block(ceiling)
        roof = None if block is None else self._vanilla_state(block.runtime_id)
        if (roof is not None and roof.unit_cube and roof.outline == _UNIT_BOX
                and not roof.unsafe_support and not roof.unresolved_overhang
                and (roof.name.endswith("_leaves") or roof.plain_masonry)):
            return self._stance_air(self.observed_block(ceiling, layer=1))
        return False

    def _ascent_step(
        self, source: tuple[int, int, int], landing: tuple[int, int, int],
    ) -> bool | None:
        sx, sy, sz = source
        lx, ly, lz = landing
        ceiling = (lx, ly + 2, lz)
        overhead = self._stance_clearance(ceiling)
        if overhead is False:
            overhead = self._ascent_low_roof(ceiling)
        # A 1.25-block rise and 1.8-block player can enter the fourth block
        # above the lower floor while still overlapping the launch column.
        clearance = (
            self._flat_stance(source), self._flat_stance(landing),
            self._stance_clearance((sx, sy + 2, sz)),
            self._stance_clearance((sx, sy + 3, sz)),
            overhead,
        )
        if False in clearance:
            return False
        return True if all(clearance) else None

    def _boosted_ascent_frames(
        self, source: tuple[int, int, int], landing: tuple[int, int, int], speed: float, *,
        start: tuple[tuple[float, float, float], tuple[float, float]] | None = None,
    ) -> tuple[bool, ...] | Literal[False] | None:
        """Find a clear grounded launch, approach, and coast to rest on the upper surface."""
        sx, sy, sz = source
        lx, ly, lz = landing
        dx, dz = lx - sx, lz - sz
        feet, velocity = ((sx + .5, float(sy), sz + .5), (0., 0.)) if start is None else start
        if (hypot(feet[0] - sx - .5, feet[2] - sz - .5) > .12 or abs(feet[1] - sy) > .005
                or max(map(abs, velocity)) >= _REST_SPEED):
            return False

        clearance = (
            self._flat_stance(source), self._flat_stance(landing),
            self._stance_air(self.observed_block((sx, sy - 1, sz), layer=1)),
            self._stance_air(self.observed_block((lx, ly - 1, lz), layer=1)),
        )
        if False in clearance:
            return False

        heights = []
        y, rise = feet[1], speed
        while True:
            height, next_rise = _jump_step(y, feet[1], rise)
            heights.append(max(ly, height) if rise < 0 else height)
            if rise < 0 and height <= ly:
                break
            y, rise = height, next_rise

        launch_clear = self._flight_clearance(feet, (feet[0], max(heights), feet[2]), swept_bounds=True)
        if launch_clear is False:
            return False
        if launch_clear is None or None in clearance:
            return None

        def progress(x, z):
            return (x - sx - .5) * dx + (z - sz - .5) * dz

        acceleration = _manual_acceleration(.1, False, False)
        # Reserve the width of the body in both columns, including the coast after contact.
        limit = 1.5 - _PLAYER_HALF_WIDTH
        uncertain = False
        for first in range(1, len(heights)):
            x, y, z = feet
            vx, vz = velocity
            braking = False
            safe = True
            frames = []
            for frame, height in enumerate(heights):
                forward = frame >= first and not braking
                if forward:
                    coast = (1 - _AIR_FRICTION ** (len(heights) - frame)) / (1 - _AIR_FRICTION)
                    if progress(x, z) + (vx * dx + vz * dz + acceleration) * coast > 1.:
                        forward, braking = False, True
                mx, mz = vx + acceleration * dx * forward, vz + acceleration * dz * forward
                new = (x + mx, height, z + mz)
                lateral = new[0] - sx - .5 if dz else new[2] - sz - .5
                if (abs(lateral) > .5 - _PLAYER_HALF_WIDTH
                        or not _PLAYER_HALF_WIDTH - .5 <= progress(new[0], new[2]) <= limit):
                    break
                clear = self._flight_clearance((x, y, z), new, swept_bounds=True)
                if clear is False:
                    break
                safe &= clear is True
                x, y, z = new
                vx, vz = _horizontal_velocity(mx, mz, frame == 0)
                frames.append(forward)
            else:
                if progress(x, z) <= .5:
                    continue
                while vx or vz:
                    new = (x + vx, y, z + vz)
                    clear = self._flight_clearance((x, y, z), new, swept_bounds=True)
                    if clear is False:
                        break
                    safe &= clear is True
                    x, y, z = new
                    vx, vz = _horizontal_velocity(vx, vz, True)
                    frames.append(False)
                else:
                    if min(x - lx, lx + 1 - x, z - lz, lz + 1 - z) > _PLAYER_HALF_WIDTH:
                        if safe:
                            return tuple(frames)
                        uncertain = True
        return None if uncertain else False

    def _ordinary_stone_support(self, position: tuple[int, int, int]) -> bool | None:
        return self._dry_full_support(position, ("minecraft:stone",))

    def _dry_full_support(
        self, position: tuple[int, int, int], surfaces: tuple[str, ...] | None = None, *,
        excluded: tuple[str, ...] = (), ordinary_friction: bool = False,
    ) -> bool | None:
        floor = self.observed_block(position)
        state = None if floor is None else self._vanilla_state(floor.runtime_id)
        if floor is not None and floor.is_air is True:
            return False
        extra = self._stance_air(self.observed_block(position, layer=1))
        if extra is False:
            return False
        if state is None:
            return None
        if (not state.unit_cube or state.unsafe_support or state.name in excluded
                or surfaces is not None and state.name not in surfaces):
            return False
        if ordinary_friction and (state.friction != 0.6 or state.unresolved_overhang
                                  or state.name == "minecraft:soul_soil"):
            return False
        return extra

    def _parkour_support(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.observed_block(position)
        if floor is not None and floor.is_air is True:
            return False
        state = None if floor is None else self._vanilla_state(floor.runtime_id)
        if state is None:
            return None
        if (not state.unit_cube or state.unsafe_support or not (
                state.plain_masonry or state.name.startswith("minecraft:prismarine")
                or state.name in _DRY_CRUISE_FLOORS)):
            return False
        return self._stance_air(self.observed_block(position, layer=1))

    def _dry_lower_masonry_slab(self, position: tuple[int, int, int]) -> bool | None:
        floor = self.observed_block(position)
        extra = self._stance_air(self.observed_block(position, layer=1))
        if extra is False or (floor is not None and floor.is_air is True):
            return False
        state = None if floor is None else self._vanilla_state(floor.runtime_id)
        if state is None:
            return None
        if (state.name not in ("minecraft:smooth_stone_slab", "minecraft:stone_brick_slab",
                               "minecraft:deepslate_brick_slab")
                or state.collision_boxes != ((0, 0, 0, 1, 0.5, 1),)):
            return False
        properties = _vanilla_state_properties(state.name, floor.runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        return extra if properties.get("minecraft:vertical_half") == "bottom" else False

    def _lower_slab_lane(self, source: tuple[int, int, int], dx: int, dz: int, stride: int) -> bool | None:
        """Check the dry, straight strip between two full-height banks."""
        sx, y, sz = source
        known = True
        for column in (*range(1, stride), 0, stride):
            x, z = sx + column * dx, sz + column * dz
            floor = (x, y - 1, z)
            support = (self._dry_full_support(floor, ("minecraft:stone", "minecraft:grass_block"))
                       if column in (0, stride) else self._dry_lower_masonry_slab(floor))
            if support is False:
                return False
            feet = self._stance_clearance((x, y, z))
            head = self._stance_clearance((x, y + 1, z))
            if feet is False or head is False:
                return False
            known = known and support is True and feet is True and head is True
        return True if known else None

    def _still_water(self, position: tuple[int, int, int]) -> bool | None:
        block = self.observed_block(position)
        extra = self._stance_air(self.observed_block(position, layer=1))
        if extra is False or (block is not None and block.is_air is not None
                              and block.runtime_id != _SOURCE_WATER_HASH):
            return False
        return True if block is not None and block.runtime_id == _SOURCE_WATER_HASH and extra is True else None

    def _water_surface_extent(self, source, dx, dz, limit):
        x, y, z = source
        first = 1
        surface = self._still_water((x + dx, y - 1, z + dz))
        if surface is False:
            first = 2
            surface = self._still_water((x + 2 * dx, y - 1, z + 2 * dz))
        if surface is not True:
            return None
        for n in range(first + 1, limit + 1):
            surface = self._still_water((x + n * dx, y - 1, z + n * dz))
            if surface is not True:
                return n if surface is False else -1
        return -1

    def _wading_water_crossing(self, source, dx, dz, stride) -> _WadingShore | bool | None:
        # 2259's verified stock palette reports the same source-water
        # identity. Preserve every depth, dry support, headroom and auxiliary
        # layer check below; other water traversal families remain separate.
        if (not self.hashed_runtime_ids or self._protocol not in (2225, 2259)
                or self._protocol == 2259 and not self._can_read_block_state()):
            return False
        x, y, z = source

        def at(n, height):
            return x + n * dx, height, z + n * dz

        def dry(n):
            return (self._dry_full_support(at(n, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                    self._stance_clearance(at(n, y)), self._stance_clearance(at(n, y + 1)))

        first = self._still_water(at(1, y - 1))
        if first is False:
            first = self._still_water(at(2, y - 1))
            if first is False:
                return False
            entry = 2
        else:
            entry = 1
        checks = [first, *(ok for n in range(entry) for ok in dry(n))]
        depths = [0] * entry
        for n in range(entry, stride):
            surface = self._still_water(at(n, y - 1))
            if surface is False:
                return False
            checks.append(surface)
            depth = 1
            for level in (y - 2, y - 3):
                water = self._still_water(at(n, level))
                if water is True:
                    depth += 1
                else:
                    checks.append(self._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                                  if water is False else None)
                    break
            depths.append(depth)
            checks.extend(self._stance_clearance(at(n, level)) for level in range(y, y + 3))
        checks.extend(dry(stride))
        checks.extend(dry(stride + 1))
        checks.extend(self._stance_clearance(at(n, y + 2)) for n in (stride, stride + 1))
        if False in checks:
            return False
        if not all(checks):
            return None
        if depths[-1] != 1 or 3 not in depths:
            return False
        deep, last_deep = depths.index(3), len(depths) - 1 - depths[::-1].index(3)
        shoal = last_deep + 1
        if (any(d != 3 for d in depths[deep:shoal])
                or any(b < a for a, b in zip(depths[:deep], depths[1:deep]))
                or any(a - b not in (0, 1) for a, b in zip(depths[shoal - 1:], depths[shoal:]))):
            return False
        return _WadingShore(tuple(depths), deep, shoal)

    def _roofed_water_crossing(self, source, dx, dz, stride) -> _RoofedWaterShore | bool | None:
        if self._protocol != 2225 or not self.hashed_runtime_ids or stride != 4:
            return False
        x, y, z = source
        depth, headroom = 4, 2

        def at(column, level):
            return x + column * dx, level, z + column * dz

        # The backed banks and roof enclose the centered sweep. Neighbouring
        # shapes outside its width need no inferred collision data.
        checks = [self._stance_clearance(at(n, level)) for n in range(stride + 1)
                  for level in range(y, y + headroom)]
        checks.extend(self._dry_full_support(at(n, y + headroom)) for n in range(stride + 1))
        checks.extend(self._still_water(at(n, level)) for n in range(1, stride)
                      for level in range(y - depth, y))
        checks.extend(self._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                      for n in (0, stride) for level in range(y - depth, y))
        checks.extend(self._dry_full_support(at(stride + 1, level))
                      for level in range(y, y + headroom))
        if False in checks:
            return False
        return _RoofedWaterShore(depth, headroom) if all(checks) else None

    def _still_water_crossing(
        self, source: tuple[int, int, int], dx: int, dz: int, stride: int,
    ) -> tuple[int, bool, bool] | bool | None:
        """Return the dry length, a solid step at its end, and a shallow entry."""
        if self._protocol != 2225 or not self.hashed_runtime_ids:
            return False
        x, y, z = source

        def at(column, level):
            return x + column * dx, level, z + column * dz

        first = self._still_water(at(2, y - 1))
        if first is False:
            return False
        entry_floor = at(2, y - 3)
        entry_water = self._still_water(entry_floor)
        shallow_entry = entry_water is False
        required = [first, self._dry_full_support(entry_floor) if shallow_entry else entry_water]
        # A centered lane contains the full player width. The entry may be
        # shallower before the player submerges, and only the swept depth matters.
        for column in range(2, stride):
            if column == 2:
                required.append(self._still_water(at(column, y - 2)))
            else:
                required.extend(self._still_water(at(column, level)) for level in range(y - 3, y))
            required.extend(self._stance_clearance(at(column, level)) for level in range(y, y + 3))
        def dry_column(column):
            checks = (self._dry_full_support(at(column, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                      *(self._stance_clearance(at(column, level)) for level in range(y, y + 3)))
            return False if False in checks else True if all(checks) else None

        required.extend(dry_column(column) for column in (0, 1, stride))
        for column in (1, stride):
            required.extend(self._dry_full_support(at(column, level)) for level in range(y - 3, y - 1))
        if False in required:
            return False
        if not all(required):
            return None

        # An observed full step contains the landing on a short bank. An
        # open bank needs enough supported ground for the airborne coast.
        for length in range(1, 5):
            column = stride + length
            dry = dry_column(column)
            if dry is True:
                continue
            if length >= 3:
                return length, False, shallow_entry
            step = (
                self._dry_full_support(at(column, y), excluded=_UNSTABLE_WATER_FOOTING),
                self._dry_full_support(at(column, y - 1)),
                self._stance_clearance(at(column, y + 1)),
                self._stance_clearance(at(column, y + 2)),
            )
            if all(step):
                return length, True, shallow_entry
            return False if dry is False and False in step else None
        return 5, False, shallow_entry

    def _ladder_rung(self, position: tuple[int, int, int], facing: int) -> bool | None:
        rung = self.observed_block(position)
        if rung is not None and rung.is_air is True:
            return False
        state = None if rung is None else self._vanilla_state(rung.runtime_id)
        if state is not None and state.ladder_facing != facing:
            return False
        clear = self._stance_air(self.observed_block(position, layer=1))
        if clear is False:
            return False
        return True if state is not None and clear is True else None

    def _gap_jump(
        self, source: tuple[int, int, int], landing: tuple[int, int, int],
    ) -> bool | None:
        sx, y, sz = source
        lx, _, lz = landing
        mx, mz = (sx + lx) // 2, (sz + lz) // 2
        required = [self._stance_clearance((mx, y - 1, mz)), self._ordinary_stone_support((sx, y - 1, sz)),
                    self._ordinary_stone_support((lx, y - 1, lz))]
        # The peak and the standing player's height reach into the fourth block.
        for x, z in ((sx, sz), (mx, mz), (lx, lz)):
            required.extend(self._stance_clearance((x, level, z)) for level in range(y, y + 4))
        if False in required:
            return False
        return True if all(required) else None

    def _stone_ledge_drop(
        self, source: tuple[int, int, int], runout: tuple[tuple[int, int, int], ...],
    ) -> bool | None:
        sx, sy, sz = source
        required = [self._ordinary_stone_support((sx, sy - 1, sz)),
                    self._stance_clearance(source), self._stance_clearance((sx, sy + 1, sz))]
        for x, y, z in runout:
            required.append(self._ordinary_stone_support((x, y - 1, z)))
            required.extend(self._stance_clearance((x, level, z)) for level in range(y, sy + 2))
        if False in required:
            return False
        return True if all(required) else None

    def _requestable_column(self, position: tuple[int, int, int]) -> _ColumnCoverage | None:
        x, y, z = position
        column = (x >> 4, z >> 4)
        self._read_navigation_coverage(column)
        state = self._coverage.get(column)
        return state if state is not None and y >> 4 in state.requestable_sections else None

    def _section_observed(self, section: tuple[int, int, int]) -> bool:
        if section in self._sub_chunks:
            return True
        x, y, z = section
        state = self._coverage.get((x, z))
        return state is not None and y in state.announced_air_sections

    def _new_navigation_terrain_reads(self) -> _NavigationTerrainReads:
        reads = _NavigationTerrainReads()
        self._navigation_terrain_reads.add(reads)
        return reads

    @contextmanager
    def _track_navigation_terrain(self, reads: _NavigationTerrainReads):
        previous = self._collect_navigation_reads
        self._collect_navigation_reads = reads
        try:
            yield
        finally:
            self._collect_navigation_reads = previous

    def _navigation_coverage(self, column):
        state = self._coverage.get(column)
        return ((False, range(0), range(0)) if state is None
                else (state.announced, state.requestable_sections, state.announced_air_sections))

    def _read_navigation_coverage(self, column):
        if self._collect_navigation_reads is not None:
            reads = self._collect_navigation_reads
            if column not in reads.coverage:
                reads.coverage[column] = self._navigation_coverage(column)

    def _navigation_terrain_current(self, reads: _NavigationTerrainReads) -> bool:
        return not reads.changed and all(self._navigation_coverage(column) == state
                                         for column, state in reads.coverage.items())

    def _navigation_section_observed(self, section):
        if self._collect_navigation_reads is not None:
            self._collect_navigation_reads.sections.add(section)
            if section not in self._sub_chunks:
                self._read_navigation_coverage((section[0], section[2]))
        return self._section_observed(section)

    @contextmanager
    def _track_missing_sections(self) -> Iterator[set[tuple[int, int, int]]]:
        """Collect missing section keys during synchronous terrain checks."""
        previous = self._missing_sections
        self._missing_sections = missing = set()
        try:
            yield missing
        finally:
            self._missing_sections = previous

    def _record_missing_sections(self, sections):
        if self._missing_sections is not None:
            self._missing_sections.update(sections)

    def _subscribe_sub_chunk_failures(self, callback):
        if self._closed:
            raise ConnectionError("world observation ended")
        return PacketConnection._subscribe(self._sub_chunk_failures, callback)

    async def request_sub_chunk(self, position: tuple[int, int, int]) -> None:
        """Request the 16³ section containing position; submission is not a response."""
        b = self.packets.protocol.binding
        x, y, z = position
        request = b.SubChunkRequestPacket(
            dimension_type=self.dimension_id,
            center_pos=b.SubChunkPos(x=x >> 4, y=0, z=z >> 4),
            sub_chunk_pos_offsets=[b.SubChunkPacket.SubChunkPosOffset(x=0, y=y >> 4, z=0)],
        )
        await self._send_sub_chunk_request(request)

    async def _send_sub_chunk_request(self, request) -> None:
        if self._closed or int(request.dimension_type) != self.dimension_id:
            raise ConnectionError("world observation ended or changed dimension")
        x, z = int(request.center_pos.x), int(request.center_pos.z)
        column = (x, z)
        state = self._coverage.setdefault(column, _ColumnCoverage()) if self._column_is_published(x, z) else None
        await self.packets.send(request)
        if state is not None and self._coverage.get(column) is state:
            state.requested.update(int(request.center_pos.y) + int(offset.y) for offset in request.sub_chunk_pos_offsets)

    async def wait_for_update(
        self, position: tuple[int, int, int], *, layer: int = 0, timeout: float = 15
    ) -> BlockUpdate:
        """Wait for a *new* UpdateBlock packet, not a snapshot of the world."""
        binding = self.packets.protocol.binding

        def matches(raw):
            packet = self.packets.protocol.decode(raw)
            pos = (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z))
            return pos == position and int(packet.layer) == layer

        raw = await self.packets.wait_for_packet(
            binding.UpdateBlockPacket.ID, timeout=timeout, match=matches
        )
        packet = self.packets.protocol.decode(raw)
        return BlockUpdate(position, int(packet.runtime_id), int(packet.layer))

    async def place_against(
        self, against: BlockUpdate | BlockObservation, *, face: int = 1,
        slot: int = 0, click_pos: tuple[float, float, float] | None = None,
    ) -> int:
        """Submit a block-face interaction; return the input tick, not acceptance.

        The support may come from an UpdateBlock or an observed sub-chunk.
        Observe the resulting block and/or BDS state to establish the effect.
        """
        b = self.packets.protocol.binding
        item = await self.inventory.wait_for_item(slot)
        x, y, z = await self.movement.wait_for_position_sync()
        await self.inventory.announce_equipment(slot, item)
        px, py, pz = against.position
        if click_pos is None:
            dx, dy, dz = FACE_OFFSETS.get(face, (0, 0, 0))
            click_pos = (0.5 + dx * 0.5, 0.5 + dy * 0.5, 0.5 + dz * 0.5)
        transaction = b.ItemUseInventoryTransaction(
            transaction=b.InventoryTransaction(actions=[]),
            action_type=b.ItemUseInventoryTransaction.ActionType.PLACE,
            trigger_type=b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT,
            pos=b.BlockPos(x=px, y=py, z=pz),
            face=face,
            slot=slot,
            hand=b.HandSlot.MAINHAND,
            item=item,
            from_pos=b.Vec3(x=x, y=y, z=z),
            click_pos=b.Vec3(x=click_pos[0], y=click_pos[1], z=click_pos[2]),
            target_block_id=against.runtime_id or 0,
            client_predicted_result=b.ItemUseInventoryTransaction.PredictedResult.SUCCESS,
            client_cooldown_state=b.ItemUseInventoryTransaction.ClientCooldownState.OFF,
        )
        packed = b.PackedItemUseLegacyInventoryTransaction(
            id=b.ItemStackLegacyRequestId(raw_id=0),
            slots=None,
            transaction=transaction,
        )
        return await self.movement.send_item_use(packed)

    @property
    def mining_target(self) -> MiningTarget | None:
        return None if self._mining_completed else self._mining_target

    def subscribe_mining_events(self, callback: Callable[[MiningEvent], None]) -> Callable[[], None]:
        if self._closed or self.packets._reader_end_result()[0]:
            raise ConnectionError("mining session is closed")
        key = object()
        self._mining_observers[key] = callback

        def unsubscribe():
            self._mining_observers.pop(key, None)

        return unsubscribe

    def _begin_mining_attempt(self, target: MiningTarget) -> _MiningAttempt:
        self._end_mining_attempt(reason="replaced")
        attempt = _MiningAttempt(self.dimension_id, target)
        self._mining_attempt = attempt
        return attempt

    def _end_mining_attempt(
        self, *, block: BlockObservation | None = None, reason: _MiningAbortReason | None = None,
    ) -> None:
        attempt = self._mining_attempt
        if attempt is None:
            return
        self._mining_attempt = None
        if attempt.expiry is not None:
            attempt.expiry.cancel()
        if self._mining_observers and (block is not None or reason is not None):
            loop = asyncio.get_running_loop()
            if attempt.expiry is not None and loop.time() >= attempt.expiry.when():
                return
            target = MiningTarget(tuple(attempt.target.position), attempt.target.face)
            event = MiningEvent("completed" if block is not None else "aborted", attempt.dimension_id,
                                target, block, reason)
            # Finish the packet dispatch or input commit before running caller code.
            loop.call_soon(self._deliver_mining_event, event, tuple(self._mining_observers))

    def _deliver_mining_event(self, event: MiningEvent, registrations: tuple[object, ...]) -> None:
        observers = self._mining_observers
        self._notify_observers((observers[key] for key in registrations if key in observers), event)

    def _observe_mining_air(self, position: tuple[int, int, int]) -> None:
        held = self.mining_target
        attempt = self._mining_attempt
        held_here = held is not None and tuple(held.position) == position
        attempt_here = attempt is not None and tuple(attempt.target.position) == position
        if not held_here and not attempt_here:
            return
        block = self.observed_block(position)
        if block is None or block.is_air is not True:
            return
        if held_here:
            self._mining_completed = True
        if attempt_here:
            self._end_mining_attempt(block=block)

    @staticmethod
    def _mining_abort_reason(error: BaseException) -> _MiningAbortReason:
        if isinstance(error, asyncio.CancelledError):
            return "cancelled"
        if isinstance(error, TimeoutError):
            return "timeout"
        if isinstance(error, MiningAborted):
            return "stopped"
        return "failed"

    def _check_mining_epoch(self, epoch: int) -> None:
        if self._mining_close is not None:
            message, cause = self._mining_close
            raise ConnectionError(message) from cause
        if self._mining_epoch != epoch:
            raise RuntimeError("world changed before submitting mining input")

    def _held_mining_generation(self, position: tuple[int, int, int]) -> int | None:
        target = self.mining_target
        if target is not None and target.position == position:
            return self._mining_generation
        return None

    def _observed_mining_input(self, target: MiningTarget, *, allow_edge_hit: bool = False):
        if target.face not in FACE_OFFSETS:
            raise ValueError("mining face must be between 0 and 5")
        block = self.observed_block(target.position)
        if block is None or block.is_air is not False or block.runtime_id is None:
            raise ValueError("mining requires an observed non-air block")
        offset = FACE_OFFSETS[target.face]
        click = tuple(0.5 + value * 0.5 for value in offset)
        eye = self.movement.input_position
        if dist(eye, tuple(base + coordinate for base, coordinate in zip(target.position, click))) > self._pick_range:
            if not allow_edge_hit or not self._has_mining_view_hit(target):
                raise ValueError("mining target is outside ordinary reach")
        return block, eye, click

    def _has_mining_view_hit(self, target: MiningTarget) -> bool:
        pose = self.movement._stationary_mining_pose()
        if pose is None:
            return False
        eye, (pitch, yaw) = pose
        aim = self.packets.protocol.binding.Vec2(x=pitch, y=yaw)
        hit = self._encoded_mining_ray(eye, aim)
        return hit.status == "hit" and hit.position == target.position and hit.face == target.face

    def _encoded_mining_ray(self, eye, aim, *, outline_at=None) -> BlockRaycastResult:
        # Use the same native float32 position and rotation as PlayerAuthInput.
        wire_eye = self.packets.protocol.binding.Vec3(x=eye[0], y=eye[1], z=eye[2])
        return trace_blocks((wire_eye.x, wire_eye.y, wire_eye.z), (aim.x, aim.y), dimension_id=self.dimension_id,
                            max_distance=self._pick_range, outline_at=outline_at or self._outline_at)

    def _encoded_mining_aim(self, eye, point, position, face, *, outline_at=None):
        b = self.packets.protocol.binding
        dx, dy, dz = (value - start for value, start in zip(point, eye, strict=True))
        aim = b.Vec2(x=degrees(-atan2(dy, hypot(dx, dz))), y=degrees(atan2(-dx, dz)))
        hit = self._encoded_mining_ray(eye, aim, outline_at=outline_at)
        if hit.status == "unknown":
            status = "unknown"
        elif hit.position == position and hit.face == face:
            status = "hit"
        else:
            status = "miss"
        return (float(aim.x), float(aim.y)), status

    def _aim_mining_face(self, position, face, click_pos, *, encoded: bool = False, outline_at=None) -> None:
        pose = self.movement._stationary_mining_pose()
        if pose is None:
            raise MiningFaceUnavailable("unknown")
        eye, _ = pose
        point = tuple(cell + local for cell, local in zip(position, click_pos, strict=True))
        if dist(eye, point) > self._pick_range:
            raise MiningFaceUnavailable("no_sample")
        hit = trace_blocks_towards(eye, point, dimension_id=self.dimension_id,
                                   max_distance=self._pick_range, outline_at=outline_at or self._outline_at)
        if hit.status == "unknown":
            raise MiningFaceUnavailable("unknown")
        if (hit.position != position or hit.face != face or hit.click_pos is None
                or dist(hit.click_pos, click_pos) > 1e-6):
            raise MiningFaceUnavailable("no_sample")
        if not encoded:
            self.movement._aim_at(point)
            return
        rotation, status = self._encoded_mining_aim(eye, point, position, face, outline_at=outline_at)
        if status != "hit":
            raise MiningFaceUnavailable("unknown" if status == "unknown" else "no_sample")
        self.movement.set_rotation(*rotation)

    def _release_mining_actions(self, target: MiningTarget | None = None) -> list:
        if self._mining_target is None:
            return []
        actions = []
        if target is None:
            target = self.mining_target
        if target is not None:
            actions.append(("ABORT_DESTROY_BLOCK", target.position, 0))
        actions.append(("STOP_DESTROY_BLOCK", (0, 0, 0), 0))
        return actions

    def _check_mining_release(self) -> None:
        if self._mining_release_unconfirmed:
            raise MiningAborted("previous mining release is unconfirmed; reconnect before mining")

    async def _submit_mining(
        self, actions, target: MiningTarget | None, epoch: int, *,
        validate: Callable[[], None] | None = None, build_item_use: Callable[[], object] | None = None,
        continuing_generation: int | None = None, on_commit: Callable[[], None] | None = None,
        send_actions: Callable | None = None, commit_at_transport: bool = False,
    ) -> int:
        self._check_mining_release()
        committed_release = False

        def commit():
            nonlocal committed_release
            self._check_mining_epoch(epoch)
            self._check_mining_release()
            if continuing_generation is not None and (
                target is None or self._held_mining_generation(target.position) != continuing_generation
            ):
                raise RuntimeError("mining target changed before continuing")
            if validate is not None:
                validate()
            if continuing_generation is None:
                self._mining_generation += 1
            self._mining_target = target
            self._mining_completed = False
            if target is not None and continuing_generation is None:
                self._begin_mining_attempt(target)
            if on_commit is not None:
                on_commit()
            committed_release = any(action == "STOP_DESTROY_BLOCK" for action, _, _ in actions)

        if send_actions is None:
            send_actions = self.movement.send_block_actions
            if commit_at_transport:
                send_actions = partial(send_actions, _commit_at_transport=True)
        try:
            return await send_actions(actions, before_send=commit, build_item_use=build_item_use)
        except (Exception, asyncio.CancelledError):
            if committed_release:
                # Submission may already have written STOP. Do not retry it or
                # assume a dimension/respawn update acknowledged player input.
                self._mining_release_unconfirmed = True
            raise

    async def start_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        return await self._hold_mining(MiningTarget(position, face), continuing=False)

    async def continue_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        return await self._hold_mining(MiningTarget(position, face), continuing=True)

    async def _hold_mining(self, target: MiningTarget, *, continuing: bool) -> int:
        epoch = self._mining_epoch
        generation = self._held_mining_generation(target.position) if continuing else None
        async with self._mining_lock:
            self._check_mining_epoch(epoch)
            if continuing and generation is None:
                generation = self._held_mining_generation(target.position)
            if generation is not None:
                actions = [("CONTINUE_DESTROY_BLOCK", target.position, target.face)]
            else:
                actions = self._release_mining_actions()
                actions.append(("START_DESTROY_BLOCK", target.position, target.face))
            try:
                return await self._submit_mining(
                    actions, target, epoch, validate=lambda: self._observed_mining_input(target, allow_edge_hit=True),
                    continuing_generation=generation,
                )
            except (Exception, asyncio.CancelledError) as error:
                if self._mining_target is target:
                    self._end_mining_attempt(reason=self._mining_abort_reason(error))
                raise

    def _interrupt_mining(self, operation: _MiningOperation, reason: Literal["stopped", "replaced"]) -> None:
        if operation.accepts_stop and not operation.interrupted.done():
            operation.interruption = reason
            operation.release_requested = True
            operation.interrupted.set_result(None)
            if operation.attempt is not None and self._mining_attempt is operation.attempt:
                self._end_mining_attempt(reason=reason)

    def _finish_mining_turn(self) -> None:
        operation = self._mining_operation
        if operation is not None and operation.successor is not None:
            # Pass the already-held lock ahead of the ordinary FIFO waiters.
            operation.successor.set_result(True)
        else:
            self._mining_operation = None
            self._mining_lock.release()

    def _cancel_mining_successor(self, operation: _MiningOperation) -> None:
        successor, operation.successor = operation.successor, None
        if successor is not None:
            if successor.done():
                # The predecessor has already passed the lock to this reservation.
                self._finish_mining_turn()
            else:
                successor.set_result(False)

    async def _acquire_mining_replacement(self, epoch: int) -> None:
        operation = self._mining_operation
        if operation is None or operation.epoch != epoch:
            await self._mining_lock.acquire()
            return
        successor = asyncio.get_running_loop().create_future()
        previous, operation.successor = operation.successor, successor
        if previous is not None:
            if previous.done():
                # The previous reservation was granted but had not taken the turn.
                successor.set_result(True)
            else:
                previous.set_result(False)
        # A matched update still wins, and its release now belongs to the handoff.
        operation.release_requested = True
        self._interrupt_mining(operation, "replaced")
        try:
            granted = await asyncio.shield(successor)
            self._check_mining_epoch(epoch)
            if not granted or operation.successor is not successor:
                raise MiningAborted("mining replacement was interrupted before START")
            _, _, failure = operation.released.result()
            if failure is not None:
                raise failure
        except BaseException:
            if operation.successor is successor:
                self._cancel_mining_successor(operation)
            raise
        operation.successor = None

    async def _settle_granted_stop(self, operation: _MiningOperation) -> None:
        try:
            await self._settle_mining(operation, (), False, None)
        except Exception:
            # Stop callers and any next replacement read the release receipt.
            pass
        finally:
            operation.stop_release = None
            self._finish_mining_turn()

    async def stop_mining(self) -> int | None:
        epoch = self._mining_epoch
        previous_hold = None
        operation = self._mining_operation
        if operation is not None:
            self._check_mining_epoch(operation.epoch)
            held = self._mining_target
            successor = operation.successor
            if (operation.attempt is None and held is not None and not self._mining_completed and successor is not None
                    and successor.done() and operation.released.result() == (False, None, None)):
                # Keep the granted turn while the explicitly stopped hold releases.
                operation.successor = None
                loop = asyncio.get_running_loop()
                operation = self._mining_operation = _MiningOperation(
                    epoch, loop.create_future(), loop.create_future(), accepts_stop=False,
                    release_requested=True, release_previous_hold=held,
                )
                self._end_mining_attempt(reason="stopped")
                operation.stop_release = asyncio.create_task(self._settle_granted_stop(operation))
            else:
                self._cancel_mining_successor(operation)
                if operation.attempt is None:
                    # An explicit stop also releases a hold that predates this call.
                    previous_hold = held
                    operation.release_previous_hold = previous_hold
                    operation.release_requested = True
                    self._end_mining_attempt(reason="stopped")
                self._interrupt_mining(operation, "stopped")
            submitted, tick, failure = await asyncio.shield(operation.released)
            if not submitted:
                self._check_mining_epoch(operation.epoch)
            if failure is not None:
                raise failure
            if submitted or previous_hold is None:
                return tick

        async with self._mining_lock:
            self._check_mining_epoch(epoch)
            if previous_hold is not None and self._mining_target is not previous_hold:
                return None
            actions = self._release_mining_actions()
            if not actions:
                self._end_mining_attempt(reason="stopped")
                return None
            return await self._submit_mining(actions, None, epoch,
                                             on_commit=lambda: self._end_mining_attempt(reason="stopped"))

    async def finish_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Submit a creative break using the server-reported game type."""
        b = self.packets.protocol.binding
        target = MiningTarget(position, face)
        epoch = self._mining_epoch
        async with self._mining_lock:
            self._check_mining_epoch(epoch)
            actions = []
            continued = None
            attempt = None

            def build_item_use():
                nonlocal continued
                self._check_mining_epoch(epoch)
                if self._player_game_type != "CREATIVE":
                    raise RuntimeError("instant break requires server-reported creative mode")
                block, eye, click = self._observed_mining_input(target)
                # The old block can complete and be replaced while we wait for the input lock.
                previous = self.mining_target
                active = self._mining_attempt
                if (previous is not None and previous.position == position
                        and active is not None and active.target.position == position):
                    continued = active
                else:
                    actions.extend(self._release_mining_actions())
                    actions.append(("START_DESTROY_BLOCK", position, face))
                actions.extend((("CONTINUE_DESTROY_BLOCK", position, face),
                                ("PREDICT_DESTROY_BLOCK", position, face)))
                slot = self.inventory.selected_slot
                transaction = b.ItemUseInventoryTransaction(
                    transaction=b.InventoryTransaction(actions=[]),
                    action_type=b.ItemUseInventoryTransaction.ActionType.DESTROY,
                    trigger_type=b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT,
                    pos=b.BlockPos(x=position[0], y=position[1], z=position[2]),
                    face=face, slot=slot, hand=b.HandSlot.MAINHAND,
                    item=self.inventory.item_or_empty(slot),
                    from_pos=b.Vec3(x=eye[0], y=eye[1], z=eye[2]),
                    click_pos=b.Vec3(x=click[0], y=click[1], z=click[2]),
                    target_block_id=block.runtime_id,
                    client_predicted_result=b.ItemUseInventoryTransaction.PredictedResult.SUCCESS,
                    client_cooldown_state=b.ItemUseInventoryTransaction.ClientCooldownState.OFF,
                )
                return b.PackedItemUseLegacyInventoryTransaction(
                    id=b.ItemStackLegacyRequestId(raw_id=0), slots=None, transaction=transaction,
                )

            def commit():
                nonlocal attempt
                attempt = self._begin_mining_attempt(target) if continued is None else continued

            def expire():
                if self._mining_attempt is attempt:
                    self._end_mining_attempt()

            try:
                tick = await self._submit_mining(actions, None, epoch, build_item_use=build_item_use, on_commit=commit)
            except (Exception, asyncio.CancelledError) as error:
                if self._mining_attempt is attempt:
                    self._end_mining_attempt(reason=self._mining_abort_reason(error))
                raise
            if attempt is not None and self._mining_attempt is attempt:
                attempt.expiry = asyncio.get_running_loop().call_later(_CREATIVE_MINING_OBSERVATION_TIMEOUT, expire)
            return tick

    def _watch_source_water_target(self, water: _SourceWaterMining) -> Callable[[], None]:
        position = water.before.position
        targets = self._source_water_targets.setdefault(position, set())
        targets.add(water)

        def unsubscribe():
            targets.remove(water)
            if not targets:
                del self._source_water_targets[position]

        return unsubscribe

    async def mine_block(
        self, position: tuple[int, int, int], *, face: int | None = 1, timeout: float = 15,
        replace_current: bool = False, allow_source_water: bool = False,
        before_start: Callable[[], None] | None = None,
        _prepare_start: Callable[[], None] | None = None,
        _accept_update: Callable[[BlockUpdate], bool] | None = None,
        _send_actions: Callable | None = None,
        _advance: Callable | None = None,
        _outline_at=None,
        _paired_break: tuple[BlockObservation, ...] = (),
        _commit_start_at_transport: bool = False,
    ) -> BlockUpdate:
        """Hold a server-authoritative break until a block update is observed.

        On hashed-runtime-ID worlds, require an air update. Palette-ID worlds
        return the first matching update; callers must interpret its runtime ID.
        Opt in to source-water receipts for verified 2225 hashed states.
        One deadline covers acquiring ownership, starting, and observing the break.
        A timed-out or cancelled break that already started is aborted.
        An explicit stop or replacement raises MiningAborted. If a release
        entered submission but did not return, reconnect before mining again.
        """
        epoch = self._mining_epoch
        self._check_mining_epoch(epoch)
        self._check_mining_release()
        if allow_source_water and (self._protocol != 2225 or self._custom_blocks or not self.hashed_runtime_ids):
            raise ValueError("source-water mining requires the verified protocol 2225 hashed block palette")
        prepare_start = _prepare_start
        automatic_face = face is None
        water = None
        unsubscribe = None
        async with asyncio.timeout(timeout) as budget:
            def check_start():
                self._check_mining_epoch(epoch)
                deadline = budget.when()
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("mining timed out before submitting START")

            if face is None:
                match = self._sample_mining_face(position, encoded=True, outline_at=_outline_at)
                if match.status != "hit":
                    raise MiningFaceUnavailable(match.status)
                position = match.position
                face = match.face
                before = self.observed_block(position)

                def prepare_automatic_start():
                    check_start()
                    current = self.observed_block(position)
                    if current is None or (self.hashed_runtime_ids and current.runtime_id == HASHED_UNKNOWN_RUNTIME_ID):
                        raise MiningFaceUnavailable("unknown")
                    if current != before:
                        raise MiningFaceUnavailable("target_changed")
                    if not self.movement._can_send_input:
                        raise MiningFaceUnavailable("unknown")
                    if _prepare_start is not None:
                        _prepare_start()
                    self._aim_mining_face(position, face, match.click_pos, encoded=True, outline_at=_outline_at)

                prepare_start = prepare_automatic_start
                if replace_current and (before is None or before.is_air is not False or before.runtime_id is None):
                    raise MiningFaceUnavailable("unknown")
            elif replace_current:
                position = _mining_position(position)
                if type(face) is not int:
                    raise ValueError("mining face must be between 0 and 5")
                target = MiningTarget(position, face)

                def observe_replacement_target():
                    check_start()
                    if not self.movement._can_send_input:
                        raise RuntimeError("player input is unavailable for mining")
                    return self._observed_mining_input(target, allow_edge_hit=True)[0]

                before = observe_replacement_target()

                def prepare_replacement_start():
                    if observe_replacement_target() != before:
                        raise ValueError("mining replacement target changed")
                    if _prepare_start is not None:
                        _prepare_start()

                prepare_start = prepare_replacement_start

            if allow_source_water:
                position = _mining_position(position)
                original = self.observed_block(position)
                if original is not None and original.runtime_id in _SOURCE_WATER_MINING_TARGETS:
                    water = _SourceWaterMining(original, automatic_face)
                    unsubscribe = self._watch_source_water_target(water)

            try:
                if _send_actions is not None:
                    # Navigation already owns movement. Never queue behind a
                    # miner which can be holding this lock while awaiting input.
                    if self._mining_lock.locked() or self._mining_target is not None:
                        raise MiningAborted("another mining action owns the input")
                    async with asyncio.timeout(0):
                        await self._mining_lock.acquire()
                elif replace_current:
                    check_start()
                    await self._acquire_mining_replacement(epoch)
                else:
                    await self._mining_lock.acquire()
            except BaseException:
                if unsubscribe is not None:
                    unsubscribe()
                raise
        try:
            self._check_mining_epoch(epoch)
            loop = asyncio.get_running_loop()
            operation = _MiningOperation(epoch, loop.create_future(), loop.create_future(), send_actions=_send_actions)
            self._mining_operation = operation
            return await self._mine_observed(
                position, face, budget.when(), before_start, operation, prepare_start, _accept_update, water, _advance,
                _paired_break, _commit_start_at_transport,
            )
        finally:
            if unsubscribe is not None:
                unsubscribe()
            self._finish_mining_turn()

    async def _mine_observed(self, position, face, deadline, before_start, operation, prepare_start,
                             accept_update, water: _SourceWaterMining | None, advance, paired_break,
                             commit_start_at_transport) -> BlockUpdate:
        b = self.packets.protocol.binding
        target = MiningTarget(position, face)
        loop = asyncio.get_running_loop()
        epoch = operation.epoch
        owner = asyncio.current_task()
        initial_cancellations = owner.cancelling()

        def check_water_target():
            current = self.observed_block(position)
            if not water.changed and current == water.before:
                return
            if water.automatic_face:
                if current is None or current.runtime_id == HASHED_UNKNOWN_RUNTIME_ID:
                    raise MiningFaceUnavailable("unknown")
                raise MiningFaceUnavailable("target_changed")
            raise ValueError("mining target changed before START")

        def start():
            check_interruption()
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError("mining timed out before submitting START")
            if water is not None:
                check_water_target()
            if before_start is not None:
                before_start()

        def remember_attempt():
            operation.attempt = self._mining_attempt

        primary_receipt = None
        observed_update = None
        removed = set()
        original = {part.position: part.runtime_id for part in paired_break}
        update_ids = (b.UpdateBlockPacket.ID, b.UpdateSubChunkBlocksPacket.ID)

        def match_parts(packet, packet_id):
            nonlocal primary_receipt
            if packet_id == b.UpdateBlockPacket.ID and int(packet.layer) != 0:
                return False
            changes = (packet,) if packet_id == b.UpdateBlockPacket.ID else packet.blocks_changed.standards
            for change in changes:
                cell = (int(change.pos.x), int(change.pos.y), int(change.pos.z))
                if cell not in original:
                    continue
                update = BlockUpdate(cell, int(change.runtime_id), 0)
                if accept_update(update):
                    removed.add(cell)
                    if cell == position:
                        primary_receipt = update
                elif update.runtime_id != original[cell] or cell in removed:
                    operation.accepts_stop = False
                    raise MiningFaceUnavailable("target_changed")
            return len(removed) == len(original)

        def matches(raw):
            nonlocal observed_update
            if raw.packet_id == b.RespawnPacket.ID:
                return self._own_ready_respawn(raw)
            if paired_break and raw.packet_id in update_ids:
                if operation.attempt is None or operation.interrupted.done():
                    return False
                if not match_parts(self.packets.protocol.decode(raw), raw.packet_id):
                    return False
                observed_update = primary_receipt
                operation.accepts_stop = False
                return True
            if raw.packet_id != b.UpdateBlockPacket.ID:
                return True
            if operation.attempt is None or operation.interrupted.done():
                return False
            packet = self.packets.protocol.decode(raw)
            cell = (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z))
            if cell != position or int(packet.layer) != 0:
                return False
            runtime_id = int(packet.runtime_id)
            if accept_update is None:
                accepted = not self.hashed_runtime_ids or runtime_id == HASHED_AIR_RUNTIME_ID
            else:
                accepted = accept_update(BlockUpdate(cell, runtime_id, 0))
            if (water is not None and water.receipt is raw and self._mining_attempt is operation.attempt
                    and self._mining_epoch == epoch):
                # This receipt settles the call without publishing an air completion or an abort.
                self._end_mining_attempt()
                accepted = True
            if accepted:
                observed_update = BlockUpdate(cell, runtime_id, 0)
                # Settle the race in the packet observer, before a waiting task wakes.
                operation.accepts_stop = False
            return accepted

        def check_interruption():
            # The private START task can acquire the input lock before the
            # cancelled lock owner gets a chance to cancel it.
            if owner.cancelling() > initial_cancellations:
                raise asyncio.CancelledError
            self._check_mining_epoch(epoch)
            if operation.interruption == "replaced":
                raise MiningAborted("mining replaced by a new mine_block call")
            if operation.interruption == "stopped":
                raise MiningAborted("mining stopped by stop_mining")

        def prepare():
            check_interruption()
            if water is not None and water.automatic_face:
                check_water_target()
            if prepare_start is not None:
                prepare_start()

        def end_attempt(error=None):
            if operation.attempt is not None and self._mining_attempt is operation.attempt:
                self._end_mining_attempt(reason=None if error is None else self._mining_abort_reason(error))

        packet_ids = (b.UpdateBlockPacket.ID, b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.RespawnPacket.ID)
        if paired_break:
            packet_ids += (b.UpdateSubChunkBlocksPacket.ID,)
        waiter = asyncio.create_task(self.packets.wait_for_packet(packet_ids, timeout=None, match=matches))
        submission = None
        update = None
        error = None
        try:
            async with asyncio.timeout_at(deadline):
                # The observer must be active before START enters the wire.
                await asyncio.sleep(0)
                check_interruption()
                actions = self._release_mining_actions()
                actions.append(("START_DESTROY_BLOCK", position, face))
                submission = asyncio.create_task(self._submit_mining(
                    actions, target, epoch, validate=start, build_item_use=prepare, on_commit=remember_attempt,
                    send_actions=operation.send_actions, commit_at_transport=commit_start_at_transport,
                ))
                await asyncio.wait((submission, operation.interrupted), return_when=asyncio.FIRST_COMPLETED)
                if submission.done():
                    submission.result()
                check_interruption()
                while True:
                    ready, _ = await asyncio.wait(
                        (waiter, operation.interrupted), return_when=asyncio.FIRST_COMPLETED,
                        timeout=0.05 if advance is not None and operation.accepts_stop else None,
                    )
                    check_interruption()
                    if ready:
                        break
                    # The matcher can accept the receipt before the waiter resumes.
                    if advance is not None and operation.accepts_stop:
                        await advance()
                raw = waiter.result()
            if raw.packet_id == b.DisconnectPacket.ID:
                raise ConnectionError("server disconnected while mining")
            self._check_mining_epoch(epoch)
            if primary_receipt is not None and raw.packet_id in update_ids:
                update = primary_receipt
            elif raw.packet_id != b.UpdateBlockPacket.ID:
                raise RuntimeError("world changed while mining")
            else:
                packet = self.packets.protocol.decode(raw)
                update = BlockUpdate(position, int(packet.runtime_id), int(packet.layer))
        except BaseException as failure:
            error = failure
            end_attempt(failure)
            raise
        finally:
            operation.accepts_stop = False
            pending = (waiter,) if submission is None else (waiter, submission)
            for task in pending:
                task.cancel()
            def keep_release_evidence(failure):
                submitted, tick, _ = operation.released.result()
                if submitted and tick is None:
                    failure.mining_release_unconfirmed = True
                    if observed_update is not None:
                        failure.break_receipt = observed_update

            try:
                await self._settle_mining(operation, pending, update is not None, error)
            except (Exception, asyncio.CancelledError) as cleanup_error:
                keep_release_evidence(cleanup_error)
                end_attempt(cleanup_error)
                raise
            else:
                if error is not None:
                    keep_release_evidence(error)
            finally:
                end_attempt()
        return update

    async def _settle_mining(
        self, operation: _MiningOperation, pending: tuple[asyncio.Task, ...],
        succeeded: bool, error: BaseException | None,
    ) -> None:
        submitted = False

        def commit_release():
            nonlocal submitted
            submitted = True
            operation.pending_release = None

        async def release_input():
            await asyncio.gather(*pending, return_exceptions=True)
            held = self._mining_target
            target = None if operation.attempt is None else operation.attempt.target
            if (self._mining_epoch != operation.epoch or held is None
                    or (held is not target and held is not operation.release_previous_hold)):
                return None
            # The observed break can end before the server's held input is released.
            release = held if succeeded or operation.release_requested else None
            operation.pending_release = asyncio.current_task()
            try:
                return await self._submit_mining(
                    self._release_mining_actions(release), None, operation.epoch, validate=commit_release,
                    send_actions=operation.send_actions,
                )
            except asyncio.CancelledError:
                self._check_mining_epoch(operation.epoch)
                raise
            finally:
                operation.pending_release = None

        # Keep the mining lock until the release settles, even when the caller
        # cancels after an independent stop has already been accepted.
        cleanup = asyncio.create_task(release_input())
        cancelled = None
        tick = failure = None
        try:
            while not cleanup.done():
                try:
                    await asyncio.wait((cleanup,))
                except asyncio.CancelledError as cancellation:
                    cancelled = cancellation
                    if not operation.release_requested:
                        cleanup.cancel()
            if cancelled is None or not cleanup.cancelled():
                tick = cleanup.result()
        except Exception as cleanup_error:
            failure = cleanup_error
            primary = cancelled if cancelled is not None else error
            if primary is None:
                raise
            # A lost transport may also reject ABORT. Keep the cause.
            primary.add_note(f"mining abort failed: {cleanup_error!r}")
        finally:
            operation.released.set_result((submitted, tick, failure))
        if cancelled is not None:
            raise cancelled
        if error is None:
            self._check_mining_epoch(operation.epoch)
