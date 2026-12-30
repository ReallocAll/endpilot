"""Actor identity, lifetime and spatial queries over the current dimension."""

import math
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field, replace
from struct import pack, unpack
from time import monotonic
from typing import Literal, NamedTuple
from uuid import UUID
from bedrock_protocol import GameType
from .block_raycast import _direction, _float32
from .entity_cursor import Box, expanded_box, trace_entities
from .entity_registry import vanilla_entity_dimensions
from .entity_state import (
    ActorEquipmentSnapshot, EntityCursorResult, EntityGeometry, EntityLifecycleEvent,
    EntityMetadataValue, EntityState, ItemPickup, NavigationTarget, PlayerEquipmentSnapshot,
    _EMPTY_METADATA, _EntityPose,
)


_Ride = tuple[int, Literal["RIDING", "PASSENGER"]]


class _PlayerFeet(NamedTuple):
    position: tuple[float, float, float]
    ride_epoch: int
    reference: Literal["feet", "standing_eye_offset"]


_PlayerFlagWords = tuple[int | None, int | None]
_PlayerRotation = tuple[float, float]
_PLAYER = "minecraft:player"
_COW = "minecraft:cow"
_SHEEP = "minecraft:sheep"
_PIG = "minecraft:pig"
_MOOSHROOM = "minecraft:mooshroom"
_CHICKEN = "minecraft:chicken"
_CLIMATE_VARIANT_TYPES = frozenset({_COW, _PIG})
_HOSTILE_CURSOR_TYPES = frozenset({"minecraft:zombie", "minecraft:skeleton"})
_VILLAGER = "minecraft:villager_v2"
_ARMOR_STAND = "minecraft:armor_stand"
_FIREWORK = "minecraft:fireworks_rocket"
_WOLF = "minecraft:wolf"
_LLAMA = "minecraft:llama"
# Compare the measured defaults to the actual binary32 metadata.
_STANDING_CURSOR_SIZES = {
    name: unpack("<ff", pack("<ff", *vanilla_entity_dimensions()[name]))
    for name in (_COW, _SHEEP, _PIG, _MOOSHROOM, _CHICKEN, "minecraft:iron_golem", *_HOSTILE_CURSOR_TYPES)
}
_VILLAGER_CURSOR_SIZE = unpack("<ff", pack("<ff", *vanilla_entity_dimensions()[_VILLAGER]))
_ARMOR_STAND_SIZE = unpack("<ff", pack("<ff", 0.5, 1.975))
_CURSOR_BODY_TYPES = frozenset(_STANDING_CURSOR_SIZES)
# Stock 2259 ordinary ground-body types with calibrated adult spawn size.
# The same-level, grounded non-forced delta contract is kept strict; do not
# infer other types or vertical/forced transitions.
_CURSOR_2259_GROUND_TYPES = frozenset({_SHEEP, "minecraft:zombie"})
_STRICT_CURSOR_FEET_TYPES = _CURSOR_BODY_TYPES - {_COW}
_GROUND_CURSOR_TYPES = _STRICT_CURSOR_FEET_TYPES - {_SHEEP}
_BLOCK_RIDER_CURSOR_TYPES = _GROUND_CURSOR_TYPES | {_COW, _SHEEP}
_ACTOR_SPAWN_FEET_TYPES = _CURSOR_BODY_TYPES | {_VILLAGER}
_ANIMAL_VIEW_HEAD_HEIGHTS = {_SHEEP: 1.105, _COW: 1.105, _PIG: 0.765, _MOOSHROOM: 1.105}
_UNBOUNDED_BOX: Box = ((-math.inf,) * 3, (math.inf,) * 3)
_EXPLICIT_GAME_MODES = frozenset((GameType.SURVIVAL, GameType.CREATIVE, GameType.ADVENTURE, GameType.SPECTATOR))


@dataclass(frozen=True, slots=True)
class _LlamaInventory:
    strength: int | None = None
    chested: bool | None = None
    tamed: bool | None = None
    baby: bool | None = None

    def slot_count(self) -> int | None:
        if self.tamed is not True or self.baby is not False or self.strength is None or self.chested is None:
            return None
        return 1 + 3 * self.strength if self.chested else 1


@dataclass(eq=False, slots=True)
class _ActorInstance:
    state: EntityState
    feet_known: bool
    # The wire binding may precede the player roster. A conflicting roster
    # claim can remain visible in state without granting authority for that ID.
    unique_id: int | None = None
    unlisted_since: int | None = None
    player_uuid: UUID | None = None
    player_feet: _PlayerFeet | None = None
    player_view: "_PlayerView | None" = None
    player_equipment: PlayerEquipmentSnapshot | None = None
    cursor_body: "_CursorBody | None" = None
    death_observed: bool = False
    riding_block: bool = False
    unlisted_game_mode: tuple[int, GameType] | None = None
    equipment: ActorEquipmentSnapshot | None = None
    cow_view_feet_known: bool = False
    pig_spawn_feet_known: bool = False
    llama_inventory: _LlamaInventory | None = None
    metadata: Mapping[int, EntityMetadataValue] = field(default_factory=lambda: _EMPTY_METADATA)
    climate_variant: int | None = None
    # Separate raw observation anchors are never a verified feet reference.
    envelope_at: float | None = None
    envelope_moving: bool = False
    # True: grounded movement report; None: actual zero-velocity item Add
    # without a later contradictory observation (not a ground report).
    # False: not qualified, including unknown spawn velocity.
    item_grounded: bool | None = False
    item_take: ItemPickup | None = None
    livestock_airborne_delta: bool = False

    def update(self, **changes):
        """Publish one immutable snapshot while retaining this appearance."""
        self.state = replace(self.state, **changes)
        return self.state

    def lose_footing(self):
        self.feet_known = self.cow_view_feet_known = self.pig_spawn_feet_known = False
        self.player_feet = self.envelope_at = None
        self.item_grounded = False
        self.livestock_airborne_delta = False

    def move(self, position, angles):
        state = self.state
        pitch, yaw, head_yaw = angles
        rotation = state.boat_rotation
        if rotation is not None:
            rotation = _last_angle(pitch, rotation[0]), _last_angle(yaw, rotation[1])
        self.player_feet = None
        return self.update(position=position, boat_rotation=rotation, pitch=_last_angle(pitch, state.pitch),
                           yaw=_last_angle(yaw, state.yaw), head_yaw=_last_angle(head_yaw, state.head_yaw))


@dataclass(frozen=True, slots=True)
class _PlayerView:
    rotation: _PlayerRotation | None
    flags: _PlayerFlagWords
    ordinary_move: bool = True
    riding_block: bool = False
    riding_move: bool = False
    game_mode: GameType | None = None


@dataclass(frozen=True, slots=True)
class _CursorBody:
    size: tuple[float | None, float | None] = (None, None)
    flags: _PlayerFlagWords = (None, None)
    scale: float | None = None
    on_ground: bool | None = None
    riding_block: bool = False


def _reported_dimension(metadata: Mapping[int, EntityMetadataValue], key: int) -> float | None:
    report = metadata.get(key)
    if report is not None and report.type_id == 3:
        value = report.value
        if math.isfinite(value) and value > 0:
            return value
    return None


def _upright_box(feet, width: float | None, height: float | None) -> Box:
    x, y, z = feet
    half = math.inf if width is None else width / 2
    top = math.inf if height is None else y + height
    return (x - half, y, z - half), (x + half, top, z + half)


def _player_flag(words: _PlayerFlagWords, flag: int) -> bool:
    index = int(flag)
    word = words[index // 64]
    return word is not None and bool(word & (1 << (index % 64)))


def _unsupported_view_pose(words: _PlayerFlagWords, binding) -> bool:
    flags = binding.ActorFlags
    return any(_player_flag(words, flag)
               for flag in (flags.RIDING, flags.GLIDING, flags.SWIMMING, flags.SLEEPING, flags.CRAWLING))


def _unsupported_player_geometry(words: _PlayerFlagWords, sleeping: bool | None, binding) -> bool:
    flags = binding.ActorFlags
    return (sleeping is True or _player_flag(words, flags.SITTING) or _player_flag(words, flags.LAYING_DOWN))


def _cursor_pose(body: _CursorBody, binding, *, standing: bool, allow_baby: bool = False) -> bool:
    flags = binding.ActorFlags
    words = body.flags
    if (None in words or body.riding_block or (not allow_baby and _player_flag(words, flags.BABY))
            or _unsupported_view_pose(words, binding)
            or _player_flag(words, flags.SITTING) or _player_flag(words, flags.LAYING_DOWN)):
        return False
    return not standing or not _player_flag(words, flags.SNEAKING)


def _is_standing_villager_body(body: _CursorBody, binding) -> bool:
    return body.size == _VILLAGER_CURSOR_SIZE and body.scale == 1.0 and _cursor_pose(body, binding, standing=True)


def _is_standing_armor_stand(body: _CursorBody, metadata, binding) -> bool:
    # An explicit box has no verified interpretation in the upright spawn model.
    if int(binding.ActorDataIDs.COLLISION_BOX) in metadata:
        return False
    # Stock protocol 2225 confirms the upright box at the AddActor feet.
    pose = metadata.get(int(binding.ActorDataIDs.POSE_INDEX))
    return (pose is not None and pose.type_id == 2 and pose.value == 0
            and body.size == _ARMOR_STAND_SIZE and body.scale == 1.0
            and _cursor_pose(body, binding, standing=True))


def _idle_ground_cursor_velocity(velocity: tuple[float, float, float] | None) -> bool:
    # Grounded stock spawns report a small downward drift in the velocity field.
    if velocity is None:
        return False
    x, y, z = velocity
    return x == z == 0 and -1e-5 <= y <= 0


def _last_angle(reported: float | None, previous: float | None = None) -> float | None:
    return reported if reported is not None and math.isfinite(reported) else previous


class ActorIndex:
    """One binding per spawn. Reverse lookups never grant a stale instance authority."""

    def __init__(self, protocol, own_runtime_id, own_entity_id, own_uuid, sync_reader):
        self.protocol = protocol
        self.sync_reader = sync_reader
        self.own_runtime_id = own_runtime_id
        self.own_entity_id = own_entity_id
        self.own_uuid = own_uuid
        self.own_cursor_body = None
        self.rides: dict[int, _Ride] = {}
        self.dimension_epoch = 0
        self.closed = False
        self.live: dict[int, _ActorInstance] = {}
        self._unique: dict[int, _ActorInstance] = {}
        self._players: dict[UUID, _ActorInstance] = {}
        self.streams = []

    def clear(self):
        self.own_cursor_body = None
        self.live.clear()
        self._unique.clear()
        self._players.clear()

    def state(self, runtime_id):
        actor = self.live.get(runtime_id)
        return actor.state if actor is not None else None

    def by_id(self, entity_id):
        return self._unique.get(entity_id)

    def runtime(self, entity_id):
        actor = self.by_id(entity_id)
        return actor.state.runtime_id if actor else None

    def player_runtime(self, uuid):
        actor = self._players.get(uuid)
        return actor.state.runtime_id if actor else None

    def install(self, actor, entity_id, events):
        runtime_id = actor.state.runtime_id
        self.retire(runtime_id, events, "replaced")
        if actor.player_uuid is not None:
            old = self._players.get(actor.player_uuid)
            if old is not None:
                self.retire(old.state.runtime_id, events, "replaced")
            self._players[actor.player_uuid] = actor
        self.claim(actor, entity_id, events, "replaced")
        self.live[runtime_id] = actor

    def claim(self, actor, entity_id, events, reason):
        if not entity_id:
            return
        previous = self.by_id(entity_id)
        if previous is not None and previous is not actor:
            self.retire(previous.state.runtime_id, events, reason)
        actor.unique_id = entity_id
        self._unique[entity_id] = actor

    def retire(self, runtime_id, events, reason):
        actor = self.live.pop(runtime_id, None)
        if actor is None:
            return
        if actor.unique_id is not None:
            del self._unique[actor.unique_id]
        if actor.player_uuid is not None:
            del self._players[actor.player_uuid]
        for stream in self.streams:
            stream.retire(runtime_id)
        if events is not None:
            events.append(EntityLifecycleEvent("left", actor.state, reason))

    def player_view(self, runtime_id: int) -> _PlayerView | None:
        actor = self.live.get(runtime_id)
        return actor.player_view if actor is not None else None

    def player_feet(self, runtime_id: int) -> _PlayerFeet | None:
        actor = self.live.get(runtime_id)
        return actor.player_feet if actor is not None else None

    def player_uuid(self, runtime_id: int) -> UUID | None:
        actor = self.live.get(runtime_id)
        return actor.player_uuid if actor is not None else None

    def cursor_body_for(self, runtime_id: int) -> _CursorBody | None:
        if runtime_id == self.own_runtime_id:
            return self.own_cursor_body
        actor = self.live.get(runtime_id)
        return actor.cursor_body if actor is not None else None

    def recheck_body_anchors(self, instance: _ActorInstance, body: _CursorBody) -> None:
        kind = instance.state.actor_type
        binding = self.protocol.binding
        strict = kind == _CHICKEN or (self.protocol.number == 2259 and kind in _CURSOR_2259_GROUND_TYPES)
        if (not _cursor_pose(body, binding, standing=True)
                or strict and (body.size != _STANDING_CURSOR_SIZES[kind] or body.scale != 1.0)):
            if kind == _COW:
                instance.cow_view_feet_known = False
            else:
                instance.feet_known = instance.livestock_airborne_delta = False
        if kind == _PIG and not _cursor_pose(body, binding, standing=True, allow_baby=True):
            instance.pig_spawn_feet_known = False

    def _retain_spawn_feet(self, instance: _ActorInstance, axes, *, rotation_only, ordinary, on_ground) -> bool:
        previous_airborne = instance.livestock_airborne_delta
        instance.livestock_airborne_delta = False
        if rotation_only:
            return instance.feet_known
        state = instance.state
        x, y, z = axes
        body = instance.cursor_body
        kind = state.actor_type
        supported = (kind == _CHICKEN and self.protocol.number == 2225
                     or kind == _SHEEP and self.protocol.number == 2259)
        if (not supported or not ordinary or body is None
                or body.size != _STANDING_CURSOR_SIZES[kind] or body.scale != 1.0
                or not _cursor_pose(body, self.protocol.binding, standing=True)
                or not state.entity_id or self.runtime(state.entity_id) != state.runtime_id
                or instance.death_observed or instance.riding_block or state.entity_id in self.rides):
            return False
        if not on_ground:
            instance.livestock_airborne_delta = y is not None
            return False
        if body.on_ground is True and instance.feet_known:
            if kind == _SHEEP:
                return y is None
            # Horizontal deltas omit unchanged axes. Stock can also step
            # onto a bottom slab without an intervening airborne report.
            return y is None or (x is not None and z is not None and y - state.position[1] == .5)
        # The complete ordinary contact report supplies the position reference;
        # the previous report distinguishes physical descent from a reset.
        return (body.on_ground is False and previous_airborne
                and x is not None and z is not None and y is not None and y < state.position[1])

    def set_cursor_body(self, runtime_id: int, body: _CursorBody | None):
        if runtime_id == self.own_runtime_id:
            self.own_cursor_body = body
        elif (actor := self.live.get(runtime_id)) is not None:
            actor.cursor_body = body

    def is_confirmed_remote_entity(self, runtime_id: int) -> bool:
        return (runtime_id != self.own_runtime_id and runtime_id in self.live
                and (self.player_uuid(runtime_id) is None or self.player_view(runtime_id) is not None))

    def metadata_instance(self, runtime_id: int) -> _ActorInstance | None:
        if not self.is_confirmed_remote_entity(runtime_id):
            return None
        if (self.own_entity_id and self.bound_entity_id(runtime_id) == self.own_entity_id
                or self.own_uuid is not None and self.player_uuid(runtime_id) == self.own_uuid):
            return None
        return self.live[runtime_id]

    def observed_entity_metadata(self, runtime_id: int) -> Mapping[int, EntityMetadataValue] | None:
        self.sync_reader()
        instance = self.metadata_instance(runtime_id)
        return None if instance is None else instance.metadata

    def equipment_for(self, runtime_id: int) -> PlayerEquipmentSnapshot | None:
        actor = self.live.get(runtime_id)
        return actor.player_equipment if actor is not None else None

    def player_equipment(self, runtime_id: int) -> PlayerEquipmentSnapshot | None:
        """Return the equipment observed for the currently visible remote player."""
        self.sync_reader()
        return self.equipment_for(runtime_id)

    def nonplayer_actor(self, runtime_id: int) -> _ActorInstance | None:
        state = self.state(runtime_id)
        if runtime_id == self.own_runtime_id or state is None or state.actor_type == _PLAYER:
            return None
        return self.live.get(runtime_id)

    def actor_equipment(self, runtime_id: int) -> ActorEquipmentSnapshot | None:
        self.sync_reader()
        instance = self.nonplayer_actor(runtime_id)
        return None if instance is None else instance.equipment

    def actor_instance(self, runtime_id: int) -> _ActorInstance | None:
        """Identify the observed actor instance across ordinary state updates."""
        self.sync_reader()
        return self.live.get(runtime_id)

    def observed_llama_inventory(self, runtime_id: int) -> _LlamaInventory | None:
        instance = self.nonplayer_actor(runtime_id)
        return None if instance is None else instance.llama_inventory

    def get_by_unique_id(self, entity_id: int) -> EntityState | None:
        instance = self.by_id(entity_id)
        if instance is not None and instance.state.entity_id == entity_id:
            return instance.state
        return None

    def actor_runtime_id(self, entity_id: int) -> int | None:
        if entity_id == self.own_entity_id:
            return self.own_runtime_id
        state = self.get_by_unique_id(entity_id)
        return state.runtime_id if state is not None else None

    def bound_entity_id(self, runtime_id: int | None) -> int | None:
        if runtime_id == self.own_runtime_id:
            return self.own_entity_id or None
        actor = self.live.get(runtime_id)
        return actor.unique_id if actor is not None else None

    def _non_player_feet(self, state: EntityState) -> tuple[float, float, float] | None:
        instance = self.live.get(state.runtime_id)
        if instance is not None and instance.feet_known and all(map(math.isfinite, state.position)):
            return state.position
        return None

    def item_footing(self, state: EntityState | None):
        """Return the live item anchor and its distinct ground report, if any."""
        if state is None or state.actor_type != "minecraft:item" or state.entity_id in self.rides:
            return None, False
        actor = self.live.get(state.runtime_id)
        if actor is None or actor.state is not state or actor.riding_block:
            return None, False
        return self._non_player_feet(state), actor.item_grounded

    def _navigation_player_uuid(self, state: EntityState) -> str | None:
        runtime_id = state.runtime_id
        if state.actor_type != _PLAYER or self.player_view(runtime_id) is None:
            return None
        uuid = self.player_uuid(runtime_id)
        return (str(uuid) if uuid is not None and uuid.int and uuid != self.own_uuid
                and self.player_runtime(uuid) == runtime_id else None)

    def _navigation_target(
        self, entity_id: int, *, exclude_dead: bool = False, expected_actor_type: str | None = None,
        expected_player_uuid: str | None = None,
    ) -> tuple[object, tuple[float, float, float] | None] | None:
        """Resolve a visible instance and its feet when the position reference is known."""
        self.sync_reader()
        instance = self.by_id(entity_id)
        if instance is None or (exclude_dead and instance.death_observed):
            return None
        state = instance.state
        if (state.entity_id != entity_id or (expected_actor_type is not None and state.actor_type != expected_actor_type)
                or (expected_player_uuid is not None and self._navigation_player_uuid(state) != expected_player_uuid)):
            return None
        feet = instance.player_feet
        if feet is not None:
            return instance, feet.position if all(map(math.isfinite, feet.position)) else None
        if state.actor_type == _VILLAGER:
            return instance, self._non_player_feet(state)
        number = self.protocol.number
        livestock = (number == 2225 and state.actor_type in {_PIG, _COW, _SHEEP, _MOOSHROOM, _CHICKEN}
                     or number == 2259 and state.actor_type == expected_actor_type == _SHEEP)
        if livestock and not instance.death_observed and not instance.riding_block:
            body = instance.cursor_body
            if (body is not None and body.on_ground is True and body.scale == 1.0
                    and body.size == _STANDING_CURSOR_SIZES[state.actor_type]):
                point, trusted = self._cursor_feet(state, self.protocol.binding)
                if trusted:
                    return instance, point
        return instance, None

    def observed_navigation_target(self, runtime_id: int) -> NavigationTarget | None:
        self.sync_reader()
        state = self.state(runtime_id)
        if state is None or not state.entity_id or self._is_local_actor(state):
            return None
        if self.get_by_unique_id(state.entity_id) is not state:
            return None
        target = self._navigation_target(state.entity_id, exclude_dead=True, expected_actor_type=state.actor_type)
        if target is None or target[1] is None:
            return None
        uuid = self._navigation_player_uuid(state)
        if state.actor_type == _PLAYER and uuid is None:
            return None
        return NavigationTarget(state, target[1], uuid)

    def _is_local_actor(self, state: EntityState) -> bool:
        return state.runtime_id == self.own_runtime_id or state.entity_id == self.own_entity_id

    def observed_entity_geometry(self, runtime_id: int, blocks) -> EntityGeometry | None:
        self.sync_reader()
        if self.closed:
            return None
        instance = self.metadata_instance(runtime_id)
        state = self.state(runtime_id)
        if instance is None or state is None or not self._cursor_geometry_protocol(state, blocks):
            return None
        binding = self.protocol.binding
        body = self.cursor_body_for(runtime_id)
        pose = self._reported_geometry_pose(state, instance, binding)
        if state.actor_type == _ARMOR_STAND:
            feet = (self._non_player_feet(state) if state.entity_id
                    and self.runtime(state.entity_id) == runtime_id
                    and body is not None and _is_standing_armor_stand(body, instance.metadata, binding)
                    else None)
            box = None
            if feet is not None:
                low, high = _upright_box(feet, *body.size)
                box = tuple(map(_float32, low)), tuple(map(_float32, high))
                pose = "standing"
        else:
            feet, box, _ = self._cursor_geometry(state, body, binding, blocks)
        reference = None
        if state.actor_type == "minecraft:item":
            if body is not None and state.entity_id not in self.rides and self._non_player_feet(state) is not None:
                reference = "box_bottom"
        elif feet is not None:
            reference = (self.live[runtime_id].player_feet.reference if state.actor_type == _PLAYER else "feet")
        return EntityGeometry(
            state, reference, feet, pose,
            _reported_dimension(instance.metadata, 53), _reported_dimension(instance.metadata, 54),
            _reported_dimension(instance.metadata, 38), box,
        )

    def _reported_geometry_pose(
        self, state: EntityState, instance: _ActorInstance, binding,
    ) -> _EntityPose | None:
        flags = binding.ActorFlags
        runtime_id = state.runtime_id
        view = self.player_view(runtime_id)
        if (instance.riding_block or self.bound_entity_id(runtime_id) in self.rides
                or (view is not None and (view.riding_block or view.riding_move))):
            return "riding"
        metadata = instance.metadata
        low, high = metadata.get(0), metadata.get(92)
        words = tuple(report.value if report is not None and report.type_id == 7 else None for report in (low, high))
        if _player_flag(words, flags.RIDING):
            return "riding"
        if state.sleeping is True or _player_flag(words, flags.SLEEPING):
            return "sleeping"
        for flag, pose in ((flags.GLIDING, "gliding"), (flags.SWIMMING, "swimming"), (flags.CRAWLING, "crawling"),
                           (flags.LAYING_DOWN, "lying"), (flags.SITTING, "sitting"), (flags.SNEAKING, "sneaking")):
            if _player_flag(words, flag):
                return pose
        if None not in words and (state.actor_type == _PLAYER or state.actor_type in _ACTOR_SPAWN_FEET_TYPES):
            return "standing"
        return None

    def _cursor_geometry_protocol(self, state: EntityState, blocks) -> bool:
        number = self.protocol.number
        return (number == 2225 or number == 2259 and state.actor_type in _CURSOR_2259_GROUND_TYPES
                and blocks._protocol == number and blocks._can_read_block_state())

    def observe_envelope_spawn(self, instance: _ActorInstance, *, linked: bool) -> None:
        state = instance.state
        if (self.protocol.number in (2225, 2259) and not instance.riding_block
                and not linked and state.entity_id not in self.rides
                and state.actor_type in vanilla_entity_dimensions() and all(map(math.isfinite, state.position))):
            instance.envelope_at = monotonic()

    def _local_uncertainty_box(self, state: EntityState, blocks) -> Box:
        """Conservative local estimate for an observed ordinary vanilla living actor.

        The raw anchor is not a proved feet position; this box is never
        selectable. Use the larger reported/default size without assuming
        that the reported scale has already been applied, and preserve a
        full dimension on both sides of the raw reference plus a margin.
        """
        instance = self.metadata_instance(state.runtime_id)
        if (blocks._protocol != self.protocol.number
                or not blocks._can_read_block_state() or instance is None
                or instance.envelope_at is None or instance.death_observed
                or instance.riding_block or not state.entity_id
                or self.runtime(state.entity_id) != state.runtime_id
                or state.entity_id in self.rides or not all(map(math.isfinite, state.position))):
            return _UNBOUNDED_BOX
        size = vanilla_entity_dimensions().get(state.actor_type)
        if size is None or not any(a.name == "minecraft:health" and math.isfinite(a.current_value)
                                   and a.current_value > 0 for a in state.attributes):
            return _UNBOUNDED_BOX
        binding = self.protocol.binding
        metadata = instance.metadata
        if int(binding.ActorDataIDs.COLLISION_BOX) in metadata:
            return _UNBOUNDED_BOX
        dimensions = tuple(_reported_dimension(metadata, k) for k in (53, 54, 38))
        width, height, scale = dimensions
        if (None in dimensions or not (.05 <= width <= 16 and .05 <= height <= 16
                                      and .125 <= scale <= 4)):
            return _UNBOUNDED_BOX
        words = tuple(report.value if report is not None and report.type_id == 7 else None
                      for report in (metadata.get(0), metadata.get(92)))
        body = _CursorBody(size=(width, height), scale=scale, flags=words)
        if not _cursor_pose(body, binding, standing=True, allow_baby=True):
            return _UNBOUNDED_BOX
        velocity = state.reported_velocity
        if velocity is None or not all(map(math.isfinite, velocity)) or max(map(abs, velocity)) > .5:
            return _UNBOUNDED_BOX
        # The live delta cache retains idle actors' last position until a
        # position/pose update. Moving estimates require a recent anchor.
        age = max(0., monotonic() - instance.envelope_at)
        moving = instance.envelope_moving or not _idle_ground_cursor_velocity(velocity)
        if moving and age > 2.:
            return _UNBOUNDED_BOX
        x, y, z = state.position
        radius = max(width, size.width) * max(1., scale)
        vertical = max(height, size.height) * max(1., scale)
        speed = next((a.current_value for a in state.attributes if a.name == "minecraft:movement"),None)
        if moving and (speed is None or not math.isfinite(speed) or not 0 <= speed <= 1.):
            return _UNBOUNDED_BOX
        # Ordinary movement speed plus the observed velocity provides a
        # conservative interpolation allowance for recent moving anchors.
        # It is an estimate, not an asserted server-side collision sweep.
        horizontal_motion = max(abs(velocity[0]), abs(velocity[2]), speed or 0.) * 20 * age if moving else 0.
        vertical_motion = max(abs(velocity[1]), .5) * 20 * age if moving else 0.
        extent = (radius + 1. + horizontal_motion, vertical + 1. + vertical_motion,
                  radius + 1. + horizontal_motion)
        return expanded_box((tuple(p-e for p,e in zip((x,y,z),extent)),
                             tuple(p+e for p,e in zip((x,y,z),extent))))

    def _cursor_uncertainty(self, state: EntityState, envelope: Box, blocks) -> Box:
        if envelope is _UNBOUNDED_BOX:
            return self._local_uncertainty_box(state, blocks)
        if self.protocol.number != 2225 or all(map(math.isfinite, (*envelope[0], *envelope[1]))):
            return envelope
        local = self._local_uncertainty_box(state, blocks)
        if local is _UNBOUNDED_BOX:
            return envelope
        low = tuple(map(max, envelope[0], local[0]))
        high = tuple(map(min, envelope[1], local[1]))
        # Conflicting evidence cannot prove the actor absent from the ray.
        return (low, high) if all(lo <= hi for lo, hi in zip(low, high, strict=True)) else envelope

    def entity_at_cursor(self, pose, blocks, max_distance: float) -> EntityCursorResult:
        self.sync_reader()
        number = getattr(self.protocol, "number", None)
        if self.closed or number not in (2225, 2259):
            pose = None
        if number == 2259 and (blocks._protocol != number or not blocks._can_read_block_state()):
            pose = None
        candidates, unresolved = [], []
        if pose is not None:
            binding = self.protocol.binding
            for actor in self.live.values():
                state = actor.state
                if self._is_local_actor(state):
                    continue
                if not self._cursor_geometry_protocol(state, blocks):
                    body = self.cursor_body_for(state.runtime_id)
                    if (number == 2259 and state.actor_type == "minecraft:item" and body is not None
                            and body.scale == 1.0 and state.entity_id
                            and self.runtime(state.entity_id) == state.runtime_id):
                        # The existing ordinary drop anchor and reported dimensions
                        # can bound uncertainty, but never select the item.
                        _, _, envelope = self._cursor_geometry(state, body, binding, blocks)
                        unresolved.append(envelope if envelope is not None else _UNBOUNDED_BOX)
                    else:
                        unresolved.append(self._local_uncertainty_box(state, blocks))
                    continue
                body = self.cursor_body_for(state.runtime_id)
                _, box, envelope = self._cursor_geometry(state, body, binding, blocks)
                if box is not None:
                    candidates.append((state, box))
                else:
                    assert envelope is not None
                    unresolved.append(self._cursor_uncertainty(state, envelope, blocks))
        status, entity, distance = trace_entities(
            pose, candidates, unresolved, max_distance=max_distance,
            trace_blocks=lambda reach: blocks._raycast_public_view(pose, reach, include_plant_outlines=False),
        )
        return EntityCursorResult(status, blocks.dimension_id, entity, distance)

    def _cursor_geometry(
        self, state: EntityState, body: _CursorBody | None, binding, blocks,
    ) -> tuple[tuple[float, float, float] | None, Box | None, Box | None]:
        width, height = (None, None) if body is None else body.size
        actor_type = state.actor_type
        if actor_type == _PIG and body is not None and _player_flag(body.flags, binding.ActorFlags.BABY):
            feet = self._baby_pig_cursor_feet(state, body, binding, blocks)
            if feet is None:
                return None, None, _UNBOUNDED_BOX
            assert width is not None and height is not None
            return feet, _upright_box(feet, width * 0.5, height * 0.5), None
        if actor_type == "minecraft:item" and width is not None and height is not None and state.entity_id not in self.rides:
            # Bound uncertainty without selecting the item.
            anchor = self._non_player_feet(state)
            return None, None, _UNBOUNDED_BOX if anchor is None else expanded_box(_upright_box(anchor, width, height))
        feet, trusted = self._cursor_feet(state, binding)
        if feet is None:
            return None, None, _UNBOUNDED_BOX
        supported = trusted
        if self.protocol.number == 2259:
            # The verified position reference is not itself a complete body.
            # Require the calibrated adult dimensions and real grounded feedback.
            supported = (supported and body is not None and body.on_ground is True
                         and body.size == _STANDING_CURSOR_SIZES.get(actor_type) and body.scale == 1.0
                         and not self.live[state.runtime_id].death_observed)
            if not supported:
                return feet if trusted else None, None, _UNBOUNDED_BOX
        elif actor_type in _GROUND_CURSOR_TYPES:
            assert body is not None
            if body.scale != 1.0 or (actor_type in _HOSTILE_CURSOR_TYPES and body.on_ground is not True):
                width, height = None, None
            grounded = (body.on_ground is True if actor_type in _HOSTILE_CURSOR_TYPES or actor_type == _CHICKEN
                        else body.on_ground is not False)
            supported = supported and grounded and body.size == _STANDING_CURSOR_SIZES[actor_type] and body.scale == 1.0
        elif body is not None and body.scale != 1.0 and (
            body.scale is not None or 38 in self.live[state.runtime_id].metadata
        ):
            width, height = None, None
        box = _upright_box(feet, width, height)
        if supported and width is not None and height is not None:
            return feet, box, None
        # Preserve independently observed planes in the ray's uncertainty envelope.
        return feet if trusted else None, None, expanded_box(box)

    def _baby_pig_cursor_feet(self, state: EntityState, body: _CursorBody, binding, blocks):
        instance = self.live[state.runtime_id]
        if (not instance.pig_spawn_feet_known or body.on_ground is False or body.scale != 0.5
            or body.size != _STANDING_CURSOR_SIZES[_PIG] or not _cursor_pose(body, binding, standing=True, allow_baby=True)
            or not state.entity_id or self.runtime(state.entity_id) != state.runtime_id
            or state.entity_id in self.rides or not all(map(math.isfinite, state.position))):
            return None
        if body.on_ground is None:
            x, y, z = state.position
            # Stock can send only the idle spawn and baby metadata for a pig on a full block.
            if y != math.floor(y) or blocks._full_cube_support((math.floor(x), int(y) - 1, math.floor(z))) is not True:
                return None
        return state.position

    def _cursor_feet(self, state: EntityState, binding):
        runtime_id, entity_id = state.runtime_id, state.entity_id
        if entity_id in self.rides:
            return None, False
        stable_identity = entity_id and self.runtime(entity_id) == runtime_id
        if state.actor_type == _PLAYER:
            view = self.player_view(runtime_id)
            feet = self._upright_player_feet(state, view, binding)
            if feet is not None and view.ordinary_move:
                return feet.position, bool(stable_identity)
            return None, False
        if state.actor_type == _VILLAGER:
            body = self.cursor_body_for(runtime_id)
            if stable_identity and body is not None and body.on_ground is True:
                feet = self._non_player_feet(state)
                return feet, feet is not None
            return None, False
        if state.actor_type in _CURSOR_BODY_TYPES:
            body = self.cursor_body_for(runtime_id)
            feet = self._non_player_feet(state)
            if (body is not None and feet is not None
                    and _cursor_pose(body, binding, standing=state.actor_type in _STRICT_CURSOR_FEET_TYPES)):
                return feet, bool(stable_identity)
        return None, False

    def _upright_player_feet(self, state: EntityState, view: _PlayerView | None, binding) -> _PlayerFeet | None:
        if (view is None or None in view.flags or view.riding_block or self.live[state.runtime_id].unique_id in self.rides
                or _unsupported_player_geometry(view.flags, state.sleeping, binding) or _unsupported_view_pose(view.flags, binding)):
            return None
        feet = self.player_feet(state.runtime_id)
        return feet if feet is not None and all(map(math.isfinite, feet.position)) else None

    def player_view_pose(self, runtime_id: int) -> tuple[tuple[float, float, float], _PlayerRotation] | None:
        """Return a visible remote player's observed eye position and (pitch, yaw)."""
        self.sync_reader()
        view = self.player_view(runtime_id)
        state = self.state(runtime_id)
        if view is None or view.rotation is None or state is None or self.live[runtime_id].unique_id is None:
            return None
        binding = self.protocol.binding
        observed = self._upright_player_feet(state, view, binding)
        if observed is None:
            return None
        feet = observed.position
        sneaking = binding.ActorFlags.SNEAKING
        height = 1.17 if _player_flag(view.flags, sneaking) else 1.52
        return (feet[0], feet[1] + height, feet[2]), view.rotation

    def entity_view_pose(self, runtime_id: int) -> tuple[tuple[float, float, float], _PlayerRotation] | None:
        """Return the view supported by the current remote entity observations."""
        self.sync_reader()
        state = self.state(runtime_id)
        if (self.closed or state is None or state.entity_id == self.own_entity_id
                or not self.is_confirmed_remote_entity(runtime_id)):
            return None
        if state.actor_type == _PLAYER:
            return self.player_view_pose(runtime_id)
        height = _ANIMAL_VIEW_HEAD_HEIGHTS.get(state.actor_type)
        if height is None or self.protocol.number != 2225:
            return None

        binding = self.protocol.binding
        body = self.cursor_body_for(runtime_id)
        if (body is None or not body.on_ground or body.size != _STANDING_CURSOR_SIZES[state.actor_type]
                or body.scale != 1.0
                or _player_flag(body.flags, binding.ActorFlags.EATING)):
            return None
        feet, supported = self._cursor_feet(state, binding)
        pitch, yaw, head_yaw = state.pitch, state.yaw, state.head_yaw
        if not supported or feet is None or pitch is None or yaw is None or head_yaw is None:
            return None
        if state.actor_type == _COW and not self.live[runtime_id].cow_view_feet_known:
            return None
        # The head offset follows the head yaw. The view itself uses the main yaw.
        head_x, _, head_z = _direction((0.0, head_yaw))
        x, y, z = feet
        return (x + 0.765 * head_x, y + height, z + 0.765 * head_z), (pitch, yaw)

    def nearest_player(
        self, origin: tuple[float, float, float] | None, match: Callable[[EntityState], bool] | None = None,
    ) -> EntityState | None:
        """Find the nearest observed remote player with a known identity and feet position."""
        return self._nearest_entity(origin, match, players_only=True)

    def nearest_entity(
        self, origin: tuple[float, float, float] | None, match: Callable[[EntityState], bool] | None = None,
    ) -> EntityState | None:
        """Find the nearest observed remote actor with a known identity and position."""
        return self._nearest_entity(origin, match, players_only=False)

    def _nearest_entity(self, origin, match, *, players_only: bool) -> EntityState | None:
        scan = self._nearest_entity_scan(origin, players_only=players_only, use_match=match is not None)
        decision = None
        try:
            while True:
                try:
                    state = scan.send(decision)
                except StopIteration as finished:
                    return finished.value
                decision = bool(match(state))
        finally:
            scan.close()

    def _nearest_entity_scan(
        self, origin, *, players_only: bool, use_match: bool = True, max_candidates: int | None = None,
    ) -> Generator[EntityState, bool | None, EntityState | None]:
        self.sync_reader()
        if self.closed or origin is None or not all(map(math.isfinite, origin)):
            return None
        nearest = None
        nearest_key = None
        actors = self.live.values()
        if use_match or players_only:
            actors = tuple(actor for actor in actors if not players_only or actor.player_feet is not None)
        if use_match and max_candidates is not None and len(actors) > max_candidates:
            raise ValueError("too many observed entities for an MCP script filter")
        matches = [] if use_match else None
        epoch = self.dimension_epoch
        for actor in actors:
            state = actor.state
            runtime_id = state.runtime_id
            if use_match and self.live.get(runtime_id) is not actor:
                continue
            if (runtime_id == self.own_runtime_id or state.entity_id == self.own_entity_id
                    or not state.entity_id or self.runtime(state.entity_id) != runtime_id):
                continue
            feet = None
            if state.actor_type == _PLAYER:
                feet = self.player_feet(runtime_id)
                if feet is None:
                    continue
                position = feet.position
            elif players_only:
                continue
            else:
                position = state.position
            if not all(map(math.isfinite, position)):
                continue
            if use_match:
                accepted = yield state
                self.sync_reader()
                if self.closed or self.dimension_epoch != epoch:
                    return None
                if not accepted or not self._nearest_candidate_current(state, feet):
                    continue
            dx, dy, dz = (coordinate - base for coordinate, base in zip(position, origin))
            key = (dx * dx + dy * dy + dz * dz, state.entity_id)
            if matches is not None:
                matches.append((key, state, feet))
            elif nearest_key is None or key < nearest_key:
                nearest, nearest_key = state, key

        # A later predicate can invalidate an earlier match. Retain alternatives
        # during callback scans so the nearest surviving match still wins.
        if matches is not None:
            for key, state, feet in matches:
                if (nearest_key is None or key < nearest_key) and self._nearest_candidate_current(state, feet):
                    nearest, nearest_key = state, key
        return nearest

    def _nearest_candidate_current(self, state: EntityState, feet: _PlayerFeet | None) -> bool:
        runtime_id = state.runtime_id
        return (self.state(runtime_id) is state
                and self.runtime(state.entity_id) == runtime_id
                and (feet is None or self.player_feet(runtime_id) is feet))
