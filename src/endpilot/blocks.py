"""Block updates, observed sub-chunks and player-initiated placement."""

import asyncio
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from heapq import nsmallest
from itertools import product
from math import atan2, ceil, degrees, dist, floor, hypot, isclose, isqrt, prod
from typing import Literal
from weakref import WeakSet

from bedrock_protocol import GameType, nbt

from .block_catalog import _blocks_2225, vanilla_blocks
from ._movement_mining import (
    Mining, MiningAborted, MiningEvent, MiningFaceUnavailable, MiningTarget,
)
from .block_location import _cell
from .block_view import (
    BlockView, BlockState, BlockStateObservation, FACE_OFFSETS, vanilla_block_state_from_properties,
)
from .terrain import Terrain
from .block_data import (
    BlockObservation, BlockUpdate, HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID,
    _ORDINARY_FLUID_BLOCKS,
    _catalog, _state_lookup, _registry_2259, _vanilla_state_properties, _vanilla_state_survival_break_observed,
)
from .block_raycast import (
    BlockRaycastResult, MiningFaceResult,
    trace_block_visibility, trace_blocks, trace_blocks_towards, trace_mining_face,
)
from .compression import PacketConnection
from .protocol import RawPacket
from .recoverable_error import RecoverableError
from .subchunks import SubChunk, _PalettedStorage, _decode_sub_chunk_actor, parse_biome_sections, parse_sub_chunk_prefix
from .terrain_storage import TerrainSectionData, _TerrainEncoder, _TerrainWriter, _cell_key, _state_bytes

_ORDINARY_MINING_REACH = 4.5
_SURVIVAL_PICK_RANGE = 6.7
_BLOCK_USE_TOLERANCE = 0.5


class _BlockUseOutOfRange(ValueError):
    """The requested face or its integer block position is out of reach."""


# Client touch selection; server use-on range validation is separate.
def _touch_pick_range(game_mode: GameType | None) -> float:
    return 12.0 if game_mode == GameType.CREATIVE else _SURVIVAL_PICK_RANGE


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
# Ordinary wood doors verified against protocol 2225 vanilla ray hits.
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


def _publisher_bounds(packet) -> tuple[int, int, int, int]:
    x, z, radius = packet.position.x, packet.position.z, packet.radius
    return ((x - radius) >> 4, (x + radius) >> 4, (z - radius) >> 4, (z + radius) >> 4)


def _column_in_bounds(bounds: tuple[int, int, int, int] | None, x: int, z: int) -> bool:
    if bounds is None:
        return True
    min_x, max_x, min_z, max_z = bounds
    return min_x <= x <= max_x and min_z <= z <= max_z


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
class _TerrainColumn:
    announced: bool = False
    requestable_sections: range = range(0)
    announced_air_sections: range = range(0)
    pending: set[int] = field(default_factory=set)
    requested: set[int] = field(default_factory=set)
    # Membership is the receipt. A None payload is a complete air section.
    received: dict[int, SubChunk | None] = field(default_factory=dict)
    updates: dict[int, dict[tuple[int, int, int, int], int]] = field(default_factory=dict)
    biomes: tuple[_PalettedStorage, ...] = ()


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


class TerrainProof:
    """Dependencies of a synchronous read, retained across yields.

    A route needs the exact observations it read. A swept volume can
    instead prove the same physical predicate again at each mutation.
    Loss of coverage on unload is terminal for both.
    """

    def __init__(self, world, predicate=None):
        self.world = world
        self.cells = defaultdict(set)
        self.sections = set()
        self.coverage = set()
        self.current = True
        self._predicate = predicate
        world._terrain_proofs.add(self)
        if predicate is not None:
            self.invalidate()

    def invalidate(self):
        self.current = False
        if self._predicate is not None:
            self.cells.clear()
            self.sections.clear()
            self.coverage.clear()
            with self.world._track_navigation_terrain(self):
                self.current = self._predicate() is True

    def unload(self, invalidated):
        if (any(invalidated((x, z)) for x, _, z in self.cells.keys() | self.sections)
                or any(map(invalidated, self.coverage))):
            self.current = False

    def read(self, key):
        x, y, z, _ = key
        self.cells[x >> 4, y >> 4, z >> 4].add(key)


class Blocks(BlockView):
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
        self.life_epoch = 0
        self._life_end: tuple[str, BaseException | None] | None = None
        self.terrain = Terrain(self)
        self.mining = Mining(self)
        self._published_bounds: tuple[int, int, int, int] | None = None
        self._dimension_definitions: dict[int, DimensionBounds] = {}
        self._replayed_dimension_data: deque[tuple[RawPacket, tuple[DimensionBounds, ...]]] = deque()
        self._terrain_storage = _terrain_storage
        self._terrain_epoch = 0
        self._navigation_revision = 0
        self._terrain_proofs = WeakSet()
        self._collect_navigation_reads: TerrainProof | None = None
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
        self._navigation_block_cache = None
        self._columns: dict[tuple[int, int], _TerrainColumn] = {}
        self._missing_sections: set[tuple[int, int, int]] | None = None
        self._sub_chunk_failures: list[Callable[[tuple[int, int, int]], None]] = []
        self._passage_clicks: dict[tuple[int, tuple[int, int, int]], object] = {}
        self._column_waiters: dict[tuple[int, int], list[_CoverageWaiter]] = {}
        self._column_observers: list[Callable[[ColumnCoverageEvent], None]] = []
        self._section_replacement_observers: list[Callable[[int, tuple[int, int, int]], None]] = []
        self._block_observers: dict[
            Callable[[BlockChange], None], tuple[int | None, Callable[[int, int], None] | None],
        ] = {}
        self._placement = None
        self._primary_observers = []
        self._direct_updates: dict[tuple, set[asyncio.Future[BlockUpdate]]] = {}
        self._block_entity_observers = []
        self._closed = False

    @property
    def interaction_idle(self) -> bool:
        return not self._closed and self.mining.available and self._placement is None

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
        self._life_end = (message, cause)
        self._end_life("closed" if closed else "disconnected")
        for waiters in self._direct_updates.values():
            for waiter in waiters:
                if not waiter.done():
                    error = ConnectionError("world observation ended")
                    error.__cause__ = cause
                    waiter.set_exception(error)
        self._direct_updates.clear()
        self._primary_observers.clear()
        self._dimension_definitions.clear()
        self._replayed_dimension_data.clear()
        self._block_entities.clear()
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
        self._block_entity_observers.clear()

    def _on_packet(self, raw) -> None:
        if self._closed:
            return
        b = self.packets.protocol.binding
        if raw.packet_id == b.ChangeDimensionPacket.ID:
            self._end_life("dimension_changed")
            previous_dimension = self.dimension_id
            new_dimension = int(self.packets.protocol.decode(raw).dimension_id)
            self.dimension_id = new_dimension
            self._terrain_epoch += 1
            leave_callbacks = []
            if previous_dimension != new_dimension:
                for observer, (dimension, on_leave) in tuple(self._block_observers.items()):
                    if on_leave is not None and dimension == previous_dimension:
                        del self._block_observers[observer]
                        leave_callbacks.append(on_leave)
            self._published_bounds = None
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
                    for column, state in self._columns.items():
                        state.biomes = ()
                        if state.announced_air_sections:
                            state.announced_air_sections = range(0)
                            self._coverage_changed(column)
                self._dimension_definitions[dimension] = bounds
        elif raw.packet_id == b.LevelChunkPacket.ID:
            self._observe_column(self.packets.protocol.decode(raw))
        elif raw.packet_id == b.BlockActorDataPacket.ID:
            packet = self.packets.protocol.decode(raw)
            pos = (int(packet.pos.x), int(packet.pos.y), int(packet.pos.z))
            if self._column_is_published(pos[0] >> 4, pos[2] >> 4):
                root = nbt.CompoundTag(packet.data)
                self._set_block_entity(pos, root)
                if self._block_entity_observers and self.packets._original_ingress(raw) is not None:
                    self._notify_observers(self._block_entity_observers, self.dimension_id, pos, root)
        elif raw.packet_id == b.UpdateBlockPacket.ID:
            packet = self.packets.protocol.decode(raw)
            update = self._apply_update(packet, int(packet.layer), direct=True)
            if update.layer == 0:
                self._report_primary((update,), direct=True)
            for waiter in self._direct_updates.pop((update.position, update.layer), ()):
                if not waiter.done():
                    waiter.set_result(update)
        elif raw.packet_id == b.UpdateSubChunkBlocksPacket.ID:
            changes = self.packets.protocol.decode(raw).blocks_changed
            primary = tuple(self._apply_update(change, 0) for change in changes.standards)
            for change in changes.extras:
                self._apply_update(change, 1)
            # Settle paired removals only after all members of the packet.
            self._report_primary(primary, direct=False)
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
                for section in tuple(self._block_entities):
                    if not self._column_is_published(section[0], section[2]):
                        self._set_section_block_entities(section, {})
                self._invalidate_columns(self.dimension_id, lambda: ColumnCoverageInvalidated("unloaded"),
                                         lambda column: not self._column_is_published(*column))
        elif raw.packet_id == b.DisconnectPacket.ID:
            self._end_observation(disconnected=True)
        elif raw.packet_id == b.RespawnPacket.ID:
            if self._own_ready_respawn(raw):
                self._end_life("respawn")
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

    def _end_life(self, reason):
        self.life_epoch += 1
        self.mining.invalidate(reason)

    def require_life(self, epoch: int) -> None:
        if self._life_end is not None:
            message, cause = self._life_end
            raise ConnectionError(message) from cause
        if self.life_epoch != epoch:
            raise RuntimeError("world changed before submitting mining input")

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
            state = self._columns.get(column)
            if state is not None:
                state.biomes = ()
            return
        state = self._columns.setdefault(column, _TerrainColumn())
        prior = state.announced, state.requestable_sections, state.announced_air_sections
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
        state.announced_air_sections = announced_air
        if prior != (True, state.requestable_sections, announced_air):
            self._coverage_changed(column)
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

    def _subscribe_primary(self, callback):
        return PacketConnection._subscribe(self._primary_observers, callback)

    def _report_primary(self, updates, *, direct):
        """Publish the applied batch once, including same-value reports."""
        self.mining.report(updates, direct=direct)
        if self._primary_observers:
            self._notify_observers(self._primary_observers, updates)

    def _apply_update(self, change, layer: int, *, direct=False) -> BlockUpdate:
        position = (int(change.pos.x), int(change.pos.y), int(change.pos.z))
        update = BlockUpdate(position, int(change.runtime_id), layer)
        if not self._column_is_published(position[0] >> 4, position[2] >> 4):
            return update
        x, y, z = position
        section = x >> 4, y >> 4, z >> 4
        column = section[0], section[2]
        if (state := self._columns.get(column)) is None:
            self._columns[column] = state = _TerrainColumn()
        updates = state.updates.setdefault(section[1], {})
        runtime_id = update.runtime_id
        key = (*position, layer)
        before = self.observed_block(position, layer=layer) if self._block_observers or self._terrain_proofs else None
        if updates.get(key) != runtime_id:
            updates[key] = runtime_id
            self._navigation_revision += 1
            if before is None or before.runtime_id != runtime_id:
                for reads in self._terrain_proofs:
                    if reads.current and key in reads.cells.get(section, ()):
                        reads.invalidate()
        storage = self._terrain_storage
        if storage is not None and storage.accepting:
            storage.sparse(self.dimension_id, position, layer, self._terrain_encoder, runtime_id)
        if layer == 0:
            self.mining.observe_update(update, direct=direct)
            self._set_block_entity(position, None)
        if self._block_observers:
            after = self.observed_block(position, layer=layer)
            if after is not None and before != after:
                self._notify_observers(self._block_observers, BlockChange(self.dimension_id, before, after))
        return update

    def _set_sub_chunk(self, key: tuple[int, int, int], chunk: SubChunk | None, block_entities=None) -> None:
        x, y, z = key
        column = (x, z)
        state = self._columns.setdefault(column, _TerrainColumn())
        replacing = y in state.received
        kind = "coverage" if state.received else "loaded"
        same = replacing and state.received[y] == chunk
        updates = state.updates.get(y, {})
        # Compare only cells actually consulted by a live route. Capture
        # once across candidates, before retiring the section's overlay.
        affected = defaultdict(set)
        invalid = set()
        for proof in self._terrain_proofs:
            if not proof.current:
                continue
            if not replacing and key in proof.sections:
                invalid.add(proof)
            else:
                for cell in proof.cells.get(key, ()):
                    if not same or cell in updates:
                        affected[cell].add(proof)
        with self._track_navigation_terrain(None):
            previous = {cell: self.observed_block(cell[:3], layer=cell[3]) for cell in affected}
            state.received[y] = chunk
            state.updates.pop(y, None)
            self._navigation_revision += 1
            for cell, before in previous.items():
                if before != self.observed_block(cell[:3], layer=cell[3]):
                    invalid.update(affected[cell])
        for proof in invalid:
            proof.invalidate()
        self.mining.observe_section(key)
        storage = self._terrain_storage
        if storage is not None and storage.accepting:
            storage.full(self.dimension_id, key, self._terrain_encoder, chunk)
        self._set_section_block_entities(key, block_entities or {})
        if replacing:
            self._notify_observers(self._section_replacement_observers, self.dimension_id, key)
            return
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
        removed = [(column, self._columns.pop(column)) for column in tuple(self._columns) if invalidated(column)]
        self._navigation_revision += 1
        for proof in self._terrain_proofs:
            proof.unload(invalidated)
        self.mining.unload(invalidated)
        for column, waiters in tuple(self._column_waiters.items()):
            if invalidated(column):
                for _, future in waiters:
                    if not future.done():
                        future.set_exception(failure())
        for column, state in removed:
            if state.received and self._column_observers:
                snapshot = self._snapshot(column, dimension_id, state)
                self._notify_observers(self._column_observers, ColumnCoverageEvent("unloaded", snapshot))

    def column_coverage(self, column: tuple[int, int]) -> ColumnCoverage:
        self._validate_column(column)
        self._read_navigation_coverage(column)
        return self._snapshot(column, self.dimension_id, self._columns.get(column))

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
            state = self._columns.get(column)
            if state is None or not all(y in state.received for y in sections):
                return None
        return tuple(self._snapshot(column, self.dimension_id, self._columns[column]) for column, _ in columns)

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
        # Subscriptions created inside raw dispatch start at the next packet.
        registering = self.packets._original_dispatch

        def observe(dimension, pos, root):
            if (self.packets._original_dispatch is not registering
                    and (position is None or position == pos)
                    and (dimension_id is None or dimension_id == dimension)):
                callback(BlockEntityUpdate(dimension, pos, nbt.CompoundTag(root)))

        return PacketConnection._subscribe(self._block_entity_observers, observe)

    def observed_block(self, position: tuple[int, int, int], *, layer: int = 0) -> BlockObservation | None:
        """Return the latest observation, or None until the server describes this layer."""
        x, y, z = position
        cell = (x, y, z, layer)
        if self._collect_navigation_reads is not None:
            self._collect_navigation_reads.read(cell)
        cache = self._navigation_block_cache
        if cache is not None:
            revision, cached = cache
            if revision != self._navigation_revision:
                cached.clear()
                self._navigation_block_cache = self._navigation_revision, cached
            elif cell in cached:
                return cached[cell]
        column, section = (x >> 4, z >> 4), y >> 4
        state = self._columns.get(column)
        runtime_id = None if state is None else state.updates.get(section, {}).get(cell)
        if runtime_id is None:
            chunk = None if state is None else state.received.get(section)
            if chunk is None:
                self._read_navigation_coverage(column)
                if state is None or section not in state.received and section not in state.announced_air_sections:
                    if self._missing_sections is not None:
                        self._missing_sections.add((column[0], section, column[1]))
                    return None
                if layer == 0:
                    air = HASHED_AIR_RUNTIME_ID if self.hashed_runtime_ids else None
                    return BlockObservation(position, air, layer, True)
            else:
                runtime_id = chunk.get_block(x & 15, y & 15, z & 15, layer)
            if runtime_id is None:
                # A complete section with no auxiliary layer proves it empty.
                return BlockObservation(position, None, layer, True) if layer == 1 else None
        result = BlockObservation(position, runtime_id, layer, self._runtime_air(runtime_id))
        if cache is not None:
            # Only direct update/chunk observations reach here. Announced air,
            # missing sections and absent layers still traverse their normal
            # coverage/missing-evidence path each time.
            cached[cell] = result
        return result

    @contextmanager
    def _cache_navigation_blocks(self):
        """Reuse immutable direct observations during one synchronous search slice."""
        previous = self._navigation_block_cache
        self._navigation_block_cache = self._navigation_revision, {}
        try:
            yield
        finally:
            self._navigation_block_cache = previous

    def _runtime_air(self, runtime_id: int) -> bool | None:
        if self.hashed_runtime_ids:
            return None if runtime_id == HASHED_UNKNOWN_RUNTIME_ID else runtime_id == HASHED_AIR_RUNTIME_ID
        state = self._vanilla_state(runtime_id)
        return None if state is None else state.is_air

    def _terrain_value(self, runtime_id: int) -> bytes:
        is_air = self._runtime_air(runtime_id)
        if is_air:
            return _state_bytes(runtime_id, True, "minecraft:air", {})
        state = self._vanilla_state(runtime_id)
        if state is None:
            return _state_bytes(runtime_id, is_air, None, {})
        properties = _vanilla_state_properties(state.name, runtime_id, hashed=self.hashed_runtime_ids, protocol=self._protocol)
        return _state_bytes(runtime_id, is_air, state.name, properties)

    def _current_terrain_column(self, column: tuple[int, int]) -> dict[int, TerrainSectionData]:
        encoder = self._terrain_encoder
        state = self._columns.get(column)
        if state is None:
            return {}
        return {
            y: TerrainSectionData._create(
                encoder.base(state.received[y]) if y in state.received else None,
                {_cell_key(*cell): encoder.cell(value) for cell, value in state.updates.get(y, {}).items()},
            )
            for y in state.received.keys() | state.updates.keys()
        }

    def _can_read_block_state(self) -> bool:
        return self._protocol == getattr(self.packets.protocol, "number", None) and (
            self._protocol == 2225 or self._protocol == self._verified_vanilla_palette_protocol == 2193
            or (self._protocol == self._verified_vanilla_palette_protocol == 2259
                and self.hashed_runtime_ids and not self._custom_blocks)
        )

    def _observation_light(self, observation):
        position, runtime_id, layer = observation.position, observation.runtime_id, observation.layer
        # An all-air section can supply a synthesized hash. Explicit air
        # still belongs to the server's verified vanilla palette.
        x,y,z=position
        column = self._columns[x >> 4, z >> 4]
        empty = observation.is_air is True and (runtime_id is None or (
            (x, y, z, layer) not in column.updates.get(y >> 4, {}) and column.received.get(y >> 4, False) is None))
        return (0,0) if empty else self._state_light(runtime_id)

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

    def observed_biome(self, position: tuple[int, int, int]) -> int | None:
        """Return the current column's observed biome ID at an integer block position."""
        x, y, z = position
        state = self._columns.get((x >> 4, z >> 4))
        if state is None or not state.biomes:
            return None
        lower, _ = self._section_range(self.dimension_id)
        section = (y >> 4) - lower
        if not 0 <= section < len(state.biomes):
            return None
        return state.biomes[section].get(x & 15, y & 15, z & 15)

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
        return all(self.terrain.stance_clearance(cell) is True for cell in body)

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

    @property
    def ordinary_placement_selection_range(self) -> float:
        return _SURVIVAL_PICK_RANGE if self._survival_touch else 5.0

    @property
    def _survival_touch(self) -> bool:
        return (getattr(self, "_player_game_type", None) == "SURVIVAL"
                and self._protocol in (2225, 2259))

    @property
    def ordinary_block_use_selection_range(self) -> float:
        return _SURVIVAL_PICK_RANGE if self._survival_touch else 4.0

    @property
    def ordinary_chest_selection_range(self) -> float:
        return _SURVIVAL_PICK_RANGE if self._survival_touch else 4.5

    def _use_position_in_range(self, eye, position) -> bool:
        # ItemUse compares the input eye with integer BlockPos, not the face or center.
        return not self._survival_touch or (eye is not None and dist(eye, position) <= _SURVIVAL_PICK_RANGE + _BLOCK_USE_TOLERANCE)

    def block_use_in_range(self, position, point, *, eye=None, placement=False) -> bool:
        if eye is None:
            eye, _ = self.movement.raycast_pose
        limit = self.ordinary_placement_selection_range if placement else self.ordinary_block_use_selection_range
        return (eye is not None and self._use_position_in_range(eye, position)
                and dist(eye, point) <= limit)

    def _sample_mining_face(self, position, *, encoded: bool = False, outline_at=None) -> MiningFaceResult:
        position = _cell(position, label="mining position")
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

    def _received_sections(self):
        for (x, z), state in self._columns.items():
            for y in state.received:
                yield x, y, z

    def _sparse_positions(self):
        for state in self._columns.values():
            for y, updates in state.updates.items():
                if y not in state.received:
                    for x, height, z, layer in updates:
                        if layer == 0:
                            yield x, height, z

    def _has_navigation_terrain(self):
        return any(state.received or state.requestable_sections for state in self._columns.values())

    def _observed_positions_in_sphere(
        self, center: tuple[int, int, int], radius: int,
    ) -> Iterator[tuple[tuple[int, int, int], int]]:
        cx, cy, cz = center
        squared = radius * radius
        for sx, sy, sz in self._received_sections():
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
        for x, y, z in self._sparse_positions():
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
        for x, y, z in self._sparse_positions():
            if abs(x - cx) + abs(y - cy) + abs(z - cz) <= distance:
                key = (x >> 4, y >> 4, z >> 4)
                sparse[key] = sparse.get(key, 0) | _vein_bit(x, y, z)
        known = set(sparse)
        known.update(
            section for section in self._received_sections()
            if sum(max((axis << 4) - coord, coord - (axis << 4) - 15, 0)
                   for axis, coord in zip(section, center)) <= distance
        )
        active = known.copy()
        pending: dict[tuple[int, int, int], int] = {}
        seed_section = tuple(axis >> 4 for axis in center)
        seed_bit = _vein_bit(*center)

        def cells(low, high, check_coverage) -> Iterator[tuple[int, int, int] | None]:
            if check_coverage and any(
                (x, y, z) not in known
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
        state = self._observed_vanilla(seed)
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

    def _requestable_column(self, position: tuple[int, int, int]) -> _TerrainColumn | None:
        x, y, z = position
        column = (x >> 4, z >> 4)
        self._read_navigation_coverage(column)
        state = self._columns.get(column)
        return state if state is not None and y >> 4 in state.requestable_sections else None

    def _section_observed(self, section: tuple[int, int, int]) -> bool:
        x, y, z = section
        state = self._columns.get((x, z))
        if self._collect_navigation_reads is not None:
            self._collect_navigation_reads.sections.add(section)
        if state is not None and y in state.received:
            return True
        self._read_navigation_coverage((x, z))
        return state is not None and y in state.announced_air_sections

    def terrain_proof(self, predicate=None) -> TerrainProof:
        return TerrainProof(self, predicate)

    @contextmanager
    def _track_navigation_terrain(self, reads: TerrainProof | None):
        previous = self._collect_navigation_reads
        self._collect_navigation_reads = reads
        try:
            yield
        finally:
            self._collect_navigation_reads = previous

    def _coverage_changed(self, column):
        self._navigation_revision += 1
        for proof in self._terrain_proofs:
            if proof.current and column in proof.coverage:
                proof.invalidate()

    def _read_navigation_coverage(self, column):
        if self._collect_navigation_reads is not None:
            self._collect_navigation_reads.coverage.add(column)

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
        state = self._columns.setdefault(column, _TerrainColumn()) if self._column_is_published(x, z) else None
        await self.packets.send(request)
        if state is not None and self._columns.get(column) is state:
            state.requested.update(int(request.center_pos.y) + int(offset.y) for offset in request.sub_chunk_pos_offsets)

    async def wait_for_update(
        self, position: tuple[int, int, int], *, layer: int = 0, timeout: float = 15
    ) -> BlockUpdate:
        """Wait for a *new* UpdateBlock packet, not a snapshot of the world."""
        self.require_life(self.life_epoch)
        key = tuple(position), layer
        waiter = asyncio.get_running_loop().create_future()
        group = self._direct_updates.setdefault(key, set())
        group.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await waiter
        finally:
            group.discard(waiter)
            if not group and self._direct_updates.get(key) is group:
                del self._direct_updates[key]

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
