"""Immutable entity, equipment, roster and effect observations."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal
from uuid import UUID
from bedrock_protocol import (
    ActorSwingSource, DataItemBytePayload, DataItemCompoundTagPayload, DataItemFloatPayload,
    DataItemInt64Payload, DataItemIntPayload, DataItemPosPayload, DataItemShortPayload, DataItemStringPayload,
    DataItemVec3Payload, GameType, HandSlot, nbt, v2168,
)
from .block_raycast import Point
from .inventory import HeldItemStack
from .player_state import PlayerEffect
from .skin import PlayerSkinSnapshot


Box = tuple[Point, Point]


@dataclass(frozen=True, slots=True)
class EntitySpawn:
    entity_id: int
    runtime_id: int
    actor_type: str
    position: tuple[float, float, float]
    variant: int | None = field(default=None, kw_only=True, compare=False)


@dataclass(frozen=True, slots=True)
class EntityMovement:
    """Coordinates sent in one server movement packet; None means axis omitted."""

    runtime_id: int
    x: float | None
    y: float | None
    z: float | None


@dataclass(frozen=True, slots=True)
class PaintingSnapshot:
    """Fields from an AddPainting packet, including its original position and direction."""

    entity_id: int
    runtime_id: int
    position: tuple[float, float, float]
    dir: int
    motif: str


@dataclass(frozen=True, slots=True)
class EntityAttributeModifier:
    """One server-reported modifier, with numeric operation and operand codes."""

    id: str
    name: str
    amount: float
    operation: int
    operand: int
    serialize: bool


@dataclass(frozen=True, slots=True)
class EntityAttribute:
    """A server-reported attribute, with None for fields omitted by the packet."""

    name: str
    min_value: float
    current_value: float
    max_value: float
    default_min_value: float | None = None
    default_value: float | None = None
    default_max_value: float | None = None
    modifiers: tuple[EntityAttributeModifier, ...] | None = None


@dataclass(frozen=True, slots=True)
class EntityState:
    """Immutable actor state, with details from item and painting packets.

    ``position`` preserves the latest packet coordinate reference. Query an
    ``EntityGeometry`` snapshot for verified feet and bounds.

    ``last_observed_offhand`` records the last offhand stack received for this
    visible remote player instance. It is ``None`` until an offhand packet
    arrives. A stack with item ID and count zero represents an observed empty hand.
    The server can omit updates, so the observed stack can be stale.

    ``gliding``, ``sneaking``, and ``sleeping`` are the latest valid server
    reports for these flags on this visible remote player instance. ``None``
    means the flag is unknown or does not apply.

    ``using_item`` holds the latest reported item-use flag for this visible
    remote player instance. ``None`` means the flag is unobserved.

    ``owner_entity_id`` holds the latest unique entity ID reported for a wolf's
    owner or the ID reported at a fishing hook's spawn. The owner can be outside
    the observed actors or player list. ``None`` means absent or unknown.

    ``sitting`` holds the latest valid sitting flag for this visible wolf
    instance. ``None`` means the flag is unknown or does not apply.

    ``firework_attached_entity_id`` is the unique ID reported in the spawn
    metadata of a firework rocket, when the packet identifies an attachment.

    ``visible_effects_value`` retains the latest signed visual-effect metadata
    value, when the server supplies it for this remote actor instance.
    ``visible_effect_ids`` reads the IDs represented by supported metadata.

    ``attributes`` holds the latest server report for each observed attribute of
    this actor instance. An empty tuple means no attributes have been observed.

    ``status_effects`` holds effects observed through MobEffect packets for this
    actor instance, ordered by effect ID. Durations are the last reported values.

    ``trade_tier`` and ``trade_experience`` hold the latest valid metadata for
    this visible villager instance. Each is ``None`` until observed.

    ``pitch``, ``yaw``, and ``head_yaw`` hold the last observed angle in
    degrees on each axis. Each is ``None`` until observed for this instance.

    ``name_tag`` holds the last custom label from actor metadata. ``None``
    means unobserved. An empty string is a reported empty label. ``name``
    retains the identity name from AddPlayer.

    ``reported_velocity`` holds the last vector from a spawn or actor motion
    packet for this visible instance. ``None`` means unobserved. A zero vector
    records a report containing three zeros.

    ``item_stack`` copies the stack descriptor from a dropped item's spawn.
    It is ``None`` when no descriptor was observed. Its ``net_id`` is the
    reported stack network ID and can be absent independently of the actor IDs.
    """

    entity_id: int
    runtime_id: int
    actor_type: str
    position: tuple[float, float, float]
    item_id: str | None = None
    item_count: int | None = None
    item_network_id: int | None = None
    name: str | None = None
    owner_entity_id: int | None = None
    is_from_fishing: bool = False
    boat_rotation: tuple[float, float] | None = None
    boat_velocity: tuple[float, float, float] = (0.0, 0.0, 0.0)
    painting: PaintingSnapshot | None = None
    last_observed_offhand: HeldItemStack | None = None
    gliding: bool | None = None
    attributes: tuple[EntityAttribute, ...] = ()
    status_effects: tuple[PlayerEffect, ...] = ()
    sneaking: bool | None = None
    sleeping: bool | None = None
    firework_attached_entity_id: int | None = None
    visible_effects_value: int | None = None
    sitting: bool | None = None
    trade_tier: int | None = None
    trade_experience: int | None = None
    pitch: float | None = None
    yaw: float | None = None
    head_yaw: float | None = None
    name_tag: str | None = None
    reported_velocity: tuple[float, float, float] | None = None
    using_item: bool | None = None
    item_stack: HeldItemStack | None = None
    armor_hidden: bool | None = None

    # Preserved by immutable updates. Both native IDs may be reused after removal.
    _appearance: object = field(default_factory=object, repr=False, compare=False, kw_only=True)

    def same_actor(self, other: "EntityState | None") -> bool:
        return other is not None and self._appearance is other._appearance

    @property
    def _drop_key(self):
        """Correlate observations, including provisional drops without a unique ID."""
        return (self.entity_id, None) if self.entity_id else (None, self.runtime_id)

    @property
    def visible_effect_ids(self) -> tuple[int, ...] | None:
        """Encoded effect IDs in descending order, or None for unknown metadata."""
        value = self.visible_effects_value
        # Protocol 2225 packs up to eight 7-bit entries, least significant first.
        # Each entry stores the six-bit ID above its ambient bit.
        if value is None or not 0 <= value < (1 << (7 * 8)):
            return None

        effect_ids: list[int] = []
        previous_id = 1 << 6  # One above the highest 6-bit ID.
        while value:
            entry = value & 0x7F
            effect_id = entry >> 1
            if not 0 < effect_id < previous_id:
                return None
            effect_ids.append(effect_id)
            previous_id = effect_id
            value >>= 7
        return tuple(effect_ids)


@dataclass(frozen=True, slots=True)
class EntityMovementUpdate:
    """A movement packet's applied entity snapshot and reported rotation and ground state."""

    entity: EntityState
    pitch: float | None
    yaw: float | None
    head_yaw: float | None
    on_ground: bool


@dataclass(frozen=True, slots=True)
class ShieldBlockEvent:
    """A server-reported shield block and the originating metadata tick."""

    runtime_id: int
    entity_id: int | None
    tick: int


_EntityLifecycleReason = Literal[
    "spawn_packet", "remove_actor", "pickup", "replaced", "roster_removed", "identity_invalidated",
    "dimension_changed",
]


@dataclass(frozen=True, slots=True)
class EntityLifecycleEvent:
    """One visible actor instance entering or leaving, with its snapshot at the transition."""

    kind: Literal["entered", "left"]
    entity: EntityState
    reason: _EntityLifecycleReason




@dataclass(frozen=True, slots=True)
class EntitySwing:
    """One received swing, with the entity and protocol fields observed at that packet."""

    runtime_id: int
    entity_id: int | None
    entity: EntityState | None
    source: ActorSwingSource | str | None
    hand: HandSlot | int | None


EntityCriticalEffectKind = Literal["critical", "magic_critical"]


@dataclass(frozen=True, slots=True)
class EntityCriticalEffect:
    """One received critical-hit visual with the target identity at that packet."""

    kind: EntityCriticalEffectKind
    runtime_id: int
    entity_id: int | None
    entity: EntityState | None
    data: float


EntityHealthEventKind = Literal["hurt", "death"]


@dataclass(frozen=True, slots=True)
class EntityHealthEvent:
    """A received actor hurt or death event with its packet-time snapshot."""

    kind: EntityHealthEventKind
    entity: EntityState


@dataclass(frozen=True, slots=True)
class EntityActorEvent:
    """One received actor event with the entity state observed at that packet."""

    entity: EntityState
    event_id: int
    data: int
    fire_at_position: tuple[float, float, float] | None


@dataclass(frozen=True, slots=True)
class EntityAttributeUpdate:
    """One attribute update and the entity snapshot after it was applied."""

    entity: EntityState
    names: tuple[str, ...]
    tick: int


@dataclass(frozen=True, slots=True)
class EntityEffectUpdate:
    """One MobEffect packet and the entity snapshot after it was applied."""

    entity: EntityState
    action: Literal["add", "update", "remove"]
    effect: PlayerEffect
    tick: int


@dataclass(frozen=True, slots=True)
class EntityVisibleEffectUpdate:
    """An applied visible-effect metadata update and its packet tick."""

    entity: EntityState
    tick: int


type _MetadataPayload = int | float | str | tuple[int, int, int] | tuple[float, float, float] | nbt.CompoundTag


@dataclass(frozen=True, slots=True, init=False)
class EntityMetadataValue:
    """One wire-typed actor metadata value. Reading an NBT value returns an independent copy."""

    type_id: int
    _value: _MetadataPayload = field(repr=False)

    def __init__(self, type_id: int, value: _MetadataPayload) -> None:
        object.__setattr__(self, "type_id", type_id)
        object.__setattr__(self, "_value", nbt.CompoundTag(value) if isinstance(value, nbt.CompoundTag) else value)

    @property
    def value(self) -> _MetadataPayload:
        return nbt.CompoundTag(self._value) if isinstance(self._value, nbt.CompoundTag) else self._value


@dataclass(frozen=True, slots=True)
class EntityMetadataUpdate:
    """One SetActorData report and the actor's committed state and metadata snapshot."""

    entity: EntityState
    tick: int
    reported_keys: tuple[int, ...]
    metadata: Mapping[int, EntityMetadataValue]


_EMPTY_METADATA: Mapping[int, EntityMetadataValue] = MappingProxyType({})
_METADATA_TYPE_IDS = {payload_type: type_id for type_id, payload_type in enumerate((
    DataItemBytePayload, DataItemShortPayload, DataItemIntPayload, DataItemFloatPayload, DataItemStringPayload,
    DataItemCompoundTagPayload, DataItemPosPayload, DataItemInt64Payload, DataItemVec3Payload,
))}


def _merge_entity_metadata(
    previous: Mapping[int, EntityMetadataValue], entries,
) -> Mapping[int, EntityMetadataValue]:
    if not entries:
        return previous
    merged = dict(previous)
    for entry in entries:
        payload = entry.payload
        type_id = _METADATA_TYPE_IDS[type(payload)]
        value = payload.value
        if type_id in (6, 8):
            value = (value.x, value.y, value.z)
        merged[int(entry.id)] = EntityMetadataValue(type_id, value)
    return MappingProxyType(merged)


@dataclass(frozen=True, slots=True)
class EntityCursorResult:
    """Closest observed target, absence of a candidate, or insufficient observations."""

    status: Literal["hit", "miss", "unknown"]
    dimension_id: int
    entity: EntityState | None = None
    distance: float | None = None


_PositionReference = Literal["feet", "standing_eye_offset", "box_bottom"]
_EntityPose = Literal["standing", "sneaking", "sitting", "lying", "swimming", "gliding", "sleeping", "crawling", "riding"]


@dataclass(frozen=True, slots=True)
class EntityGeometry:
    """One remote actor's position reference, reported pose and supported world-space geometry."""

    entity: EntityState
    position_reference: _PositionReference | None
    feet_position: tuple[float, float, float] | None
    pose: _EntityPose | None
    reported_width: float | None
    reported_height: float | None
    reported_scale: float | None
    bounding_box: Box | None


@dataclass(frozen=True, slots=True)
class NavigationTarget:
    """A remote actor and its verified feet for navigation.

    Players carry the canonical UUID from their current AddPlayer observation.
    Ordinary villagers have no player UUID.
    """

    entity: EntityState
    feet_position: tuple[float, float, float]
    player_uuid: str | None


@dataclass(frozen=True, slots=True)
class PlayerEquipmentSnapshot:
    """Visible equipment sent for one remote player; None denotes an unobserved field."""

    runtime_id: int
    entity_id: int | None
    name: str
    selected_slot: int | None = None
    main_hand: HeldItemStack | None = None
    head: HeldItemStack | None = None
    chest: HeldItemStack | None = None
    legs: HeldItemStack | None = None
    feet: HeldItemStack | None = None


@dataclass(frozen=True, slots=True)
class ActorEquipmentSnapshot:
    """Equipment reported by the server for one observed non-player actor."""

    runtime_id: int
    entity_id: int
    actor_type: str
    main_hand: HeldItemStack | None = None
    head: HeldItemStack | None = None
    chest: HeldItemStack | None = None
    legs: HeldItemStack | None = None
    feet: HeldItemStack | None = None
    body: HeldItemStack | None = None


@dataclass(frozen=True, slots=True)
class ItemPickup:
    """A server-named pickup with identities and a drop snapshot when observed."""

    item_runtime_id: int
    collector_runtime_id: int
    item_entity_id: int | None
    collector_entity_id: int | None
    item: EntityState | None


@dataclass(frozen=True, slots=True)
class PlayerListEntry:
    """Player-list identity, skin, and last explicit remote game mode."""

    uuid: UUID
    name: str
    entity_id: int
    xuid: str | None
    play_fab_id: str | None
    platform_online_id: str | None
    build_platform: int
    is_teacher: bool
    is_host: bool
    is_sub_client: bool
    color: int
    skin: PlayerSkinSnapshot | None = None
    game_mode: GameType | None = None


@dataclass(frozen=True, slots=True)
class PlayerListChange:
    """A player-list entry sent by the server. Removes carry only the UUID."""

    action: Literal["add", "remove"]
    uuid: UUID
    player: PlayerListEntry | None = None


@dataclass(frozen=True, slots=True)
class PlayerMembershipEvent:
    """One transition into or out of the server's player list."""

    kind: Literal["joined", "left"]
    player: PlayerListEntry


@dataclass(frozen=True, slots=True)
class VehicleLink:
    """A server-observed ride. Runtime IDs are absent until the actors are known."""

    vehicle_entity_id: int
    rider_entity_id: int
    role: Literal["RIDING", "PASSENGER"]
    vehicle_runtime_id: int | None
    rider_runtime_id: int | None


@dataclass(frozen=True, slots=True)
class VehicleLinkChange:
    """A link transition or loss of observation, in wire order."""

    rider_entity_id: int
    before: VehicleLink | None
    after: VehicleLink | None
    reason: Literal["link", "unobserved"]

def _actor_motion_data(packet):
    """Restore omitted components before applying a pre-2168 absolute-axis delta."""
    move = packet.move_data
    if not hasattr(move, "header") or not hasattr(move, "new_position_x"):
        return move
    flags = move.header
    return v2168.MoveActorDeltaData(
        runtime_id=move.runtime_id,
        new_position_x=move.new_position_x if flags & 1 else None,
        new_position_y=move.new_position_y if flags & 2 else None,
        new_position_z=move.new_position_z if flags & 4 else None,
        rot_x=move.rot_x if flags & 8 else None,
        rot_y=move.rot_y if flags & 16 else None,
        rot_y_head=move.rot_y_head if flags & 32 else None,
        is_on_ground=bool(flags & 64), force_move=bool(flags & 128),
        force_move_local_entity=bool(flags & 256), force_completion=bool(flags & 512),
    )
