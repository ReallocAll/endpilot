"""Apply actor packets and submit interactions against the live actor index."""

import asyncio
import math
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Literal
from uuid import UUID
from bedrock_protocol import DecodeError
from .entity_registry import vanilla_entity_dimensions
from .expression import animation
from .inventory import HeldItemStack, _stack_snapshot
from .player_state import _armor_hidden_metadata, _effect_from_packet
from .protocol import RawPacket, _read_uint, _supports_feature
from .entity_state import (
    ActorEquipmentSnapshot, EntityActorEvent, EntityAttribute, EntityAttributeModifier,
    EntityAttributeUpdate, EntityCriticalEffect, EntityCriticalEffectKind, EntityEffectUpdate,
    EntityHealthEvent, EntityHealthEventKind, EntityLifecycleEvent, EntityMetadataUpdate,
    EntityMovement, EntityMovementUpdate, EntitySpawn, EntityState, EntitySwing,
    EntityVisibleEffectUpdate, ItemPickup, PaintingSnapshot, PlayerEquipmentSnapshot, PlayerListEntry,
    ShieldBlockEvent, VehicleLink, VehicleLinkChange, _EMPTY_METADATA, _merge_entity_metadata, _actor_motion_data,
)
from .entity_view import (
    _last_angle, ActorIndex, _ACTOR_SPAWN_FEET_TYPES, _ARMOR_STAND, _ActorInstance, _BLOCK_RIDER_CURSOR_TYPES,
    _CHICKEN, _CLIMATE_VARIANT_TYPES, _COW, _CURSOR_2259_GROUND_TYPES, _CURSOR_BODY_TYPES, _CursorBody,
    _EXPLICIT_GAME_MODES, _FIREWORK, _HOSTILE_CURSOR_TYPES, _LLAMA, _LlamaInventory, _PIG, _PLAYER, _PlayerFeet,
    _PlayerFlagWords, _PlayerRotation, _PlayerView, _Ride, _STANDING_CURSOR_SIZES, _STRICT_CURSOR_FEET_TYPES,
    _VILLAGER, _WOLF, _cursor_pose, _idle_ground_cursor_velocity, _is_standing_armor_stand,
    _is_standing_villager_body, _player_flag, _unsupported_player_geometry, _unsupported_view_pose,
)
from .entity_events import _ActorEvents
from .player_roster import PlayerRoster, player_changes


def _decode_unknown_swing_source(protocol, raw: RawPacket):
    """Read the unknown textual source rejected by the native enum decoder."""
    body = raw.body
    if getattr(protocol, "number", 0) < 898 or not body or body[0] != int(protocol.binding.AnimatePacket.Action.SWING):
        return None
    for offset in range(1, min(len(body), 11)):
        if body[offset] < 128:
            break
    else:
        return None
    # The runtime varint is followed by a float and a source flag. Any nonzero byte means present.
    presence = offset + 5
    if presence >= len(body) or body[presence] == 0:
        return None
    try:
        size, start = _read_uint(memoryview(body), presence + 1)
        end = start + size
        if end + hasattr(protocol.binding.AnimatePacket, "hand_slot") != len(body):
            return None
        source = body[start:end].decode("utf-8")
        if not source:
            return None
        packet = protocol.decode(RawPacket(raw.header, body[:presence] + b"\x00" + body[end:]))
    except (DecodeError, ValueError):
        return None
    return packet, source


@dataclass(frozen=True, slots=True)
class PendingItemPickup:
    """A still-live drop from an actual collection receipt, bound to its original actor."""

    item: EntityState
    collector_runtime_id: int
    collector_entity_id: int | None
    _owner: "Entities" = field(repr=False, compare=False)
    _instance: "_ActorInstance" = field(repr=False, compare=False)
    _epoch: int = field(repr=False, compare=False)

    @property
    def current(self) -> bool:
        self._owner._sync_reader_end()
        return (not self._owner.actors.closed and self._epoch==self._owner.actors.dimension_epoch
                and self.collector_runtime_id==self._owner.actors.own_runtime_id
                and self.collector_entity_id==self._owner.actors.bound_entity_id(self.collector_runtime_id))


    def _next_own_take(self):
        return self._owner.pickups.next(predicate=lambda take: take is self.own_take)

    def _matches(self, item) -> bool:
        return (self.item.same_actor(item) and item.item_network_id == self.item.item_network_id
                and item.item_count == self.item.item_count)

    @property
    def live_item(self) -> EntityState | None:
        """The current snapshot of the originally observed item, not a replacement."""
        if self.current:
            item = self._owner.actors.state(self.item.runtime_id)
            return item if self._matches(item) else None
        return None

    @property
    def take(self) -> ItemPickup | None:
        """Historical Take of the original item, not inventory income or release."""
        take=self._instance.item_take
        return take if take is not None and self._matches(take.item) else None

    @property
    def own_take(self) -> ItemPickup | None:
        take=self.take
        if (take is not None and take.collector_runtime_id==self.collector_runtime_id
                and (self.collector_entity_id is None or take.collector_entity_id==self.collector_entity_id)):
            return take
        return None


class DropEvidence:
    """Item appearances and Takes in one observation interval.

    Only a new appearance can be a candidate. Track unrelated Takes as
    well, since they can explain the same inventory change.
    """

    def __init__(self, entities: "Entities"):
        self.entities = entities
        self._seen = set()
        self.exclude_visible()
        self.candidates: dict[tuple, PendingItemPickup] = {}
        self.takes: dict[tuple | None, ItemPickup] = {}
        self.uncertain: set[tuple] = set()

    def exclude_visible(self):
        self._seen.update(drop._drop_key for drop in self.entities.drops())

    def observe(self, subscriptions, accepts, active):
        def appearance(drop):
            key = drop._drop_key
            if key in self._seen:
                return
            self._seen.add(key)
            if active() and accepts(drop) and (pending := self.entities._bind_drop(drop)) is not None:
                self.candidates[key] = pending

        def taken(take):
            if not active():
                return
            key = None if take.item is None else take.item._drop_key
            pending = self.candidates.get(key)
            if pending is not None and (not pending.item.entity_id or pending.take is not take):
                self.uncertain.add(key)
                key = None
            if key in self.takes:
                # A second Take cannot belong to an already retired instance.
                key = None
            # Never let an unrelated foreign Take hide an unknown own one.
            if key is not None or key not in self.takes or take.collector_runtime_id == self.entities.actors.own_runtime_id:
                self.takes[key] = take

        subscriptions.callback(self.entities._drops.subscribe(appearance))
        subscriptions.callback(self.entities.pickups.subscribe(taken))

    @property
    def drops(self):
        return tuple(pending.item for pending in self.candidates.values())


def _cow_pig_climate_variant(properties, previous: int | None = None) -> int | None:
    # Stock 1.26.66 cow/pig property index 0 is the climate enum. Index 1 is sound.
    index = 0
    if any(entry.property_index == index for entry in properties.float_entries):
        return None
    values = [entry.data for entry in properties.int_entries if entry.property_index == index]
    if not values:
        return previous
    return values[0] if len(values) == 1 else None


def _cursor_body(metadata, binding, previous: _CursorBody = _CursorBody()) -> _CursorBody:
    # Protocol 2225 reports scale, width and height independently.
    width, height = previous.size
    scale = previous.scale
    for item in metadata:
        field = int(item.id)
        if field not in (38, 53, 54):
            continue
        value = float(item.payload.value) if isinstance(item.payload, binding.DataItemFloatPayload) else None
        if value is not None and (not math.isfinite(value) or value <= 0):
            value = None
        if field == 38:
            scale = value
        elif field == 53:
            width = value
        else:
            height = value
    return replace(previous, size=(width, height), scale=scale,
                   flags=_player_flag_words(metadata, binding, previous.flags))


def _player_flag_words(metadata, binding, previous: _PlayerFlagWords = (None, None)) -> _PlayerFlagWords:
    low, high = previous
    for item in metadata:
        if item.id in (0, 92):
            value = int(item.payload.value) if isinstance(item.payload, binding.DataItemInt64Payload) else None
            if item.id == 0:
                low = value
            else:
                high = value
    return low, high


def _llama_inventory(metadata, binding, previous: _LlamaInventory = _LlamaInventory()) -> _LlamaInventory:
    strength_fields = [item.payload for item in metadata if item.id == binding.ActorDataIDs.STRENGTH]
    strength = previous.strength
    if strength_fields:
        strength = None
        if len(strength_fields) == 1 and isinstance(strength_fields[0], binding.DataItemIntPayload):
            value = int(strength_fields[0].value)
            if 1 <= value <= 5:
                strength = value
    chested, tamed, baby = previous.chested, previous.tamed, previous.baby
    flags = [item for item in metadata if item.id == 0]
    if flags:
        # Protocol 2225 reports these three flags in the same low word.
        words = _player_flag_words(flags, binding) if len(flags) == 1 else (None, None)
        chested, tamed, baby = (
            None if words[0] is None else _player_flag(words, flag)
            for flag in (binding.ActorFlags.CHESTED, binding.ActorFlags.TAMED, binding.ActorFlags.BABY)
        )
    updated = _LlamaInventory(strength, chested, tamed, baby)
    return previous if updated == previous else updated


def _player_posture(words: _PlayerFlagWords, binding) -> tuple[bool | None, bool | None]:
    if words[0] is None:
        return None, None
    flags = binding.ActorFlags
    return _player_flag(words, flags.GLIDING), _player_flag(words, flags.SNEAKING)


def _player_using_item(words: _PlayerFlagWords, binding) -> bool | None:
    return None if words[0] is None else _player_flag(words, binding.ActorFlags.USINGITEM)


def _player_sleeping(metadata, binding) -> bool | None:
    sleeping = None
    for item in metadata:
        if item.id == binding.ActorDataIDs.PLAYER_FLAGS and isinstance(item.payload, binding.DataItemBytePayload):
            sleeping = bool(item.payload.value & 0x02)
    return sleeping


def _actor_name_tag(metadata, binding) -> str | None:
    return next((entry.payload.value for entry in reversed(metadata)
                 if entry.id == binding.ActorDataIDs.NAME and isinstance(entry.payload, binding.DataItemStringPayload)), None)


def _visible_effects_value(metadata, binding) -> int | None:
    return next((int(entry.payload.value) for entry in reversed(metadata)
                 if entry.id == binding.ActorDataIDs.VISIBLE_MOB_EFFECTS
                 and isinstance(entry.payload, binding.DataItemInt64Payload)), None)


def _owner_entity_id(metadata, binding, previous: int | None = None) -> int | None:
    for entry in metadata:
        if entry.id == binding.ActorDataIDs.OWNER and isinstance(entry.payload, binding.DataItemInt64Payload):
            owner = int(entry.payload.value)
            return None if owner == -1 else owner
    return previous


def _wolf_sitting(metadata, binding, previous: bool | None = None) -> bool | None:
    flag = binding.ActorFlags.SITTING
    words = _player_flag_words(metadata, binding)
    if words[int(flag) // 64] is None:
        return previous
    return _player_flag(words, flag)


def _villager_trade_progress(
    metadata, binding, tier: int | None = None, experience: int | None = None,
) -> tuple[int | None, int | None]:
    ids = binding.ActorDataIDs
    for entry in metadata:
        if not isinstance(entry.payload, binding.DataItemIntPayload):
            continue
        if entry.id == ids.TRADE_TIER:
            tier = int(entry.payload.value)
        elif entry.id == ids.TRADE_EXPERIENCE:
            experience = int(entry.payload.value)
    return tier, experience


def _actor_angle(value: int) -> float:
    # Packed actor angles are unsigned fractions of a turn.
    return (int(value) & 255) * 360 / 256


def _spawn_velocity(packet) -> tuple[float, float, float] | None:
    velocity = getattr(packet, "velocity", None)
    if velocity is None:
        return None
    return float(velocity.x), float(velocity.y), float(velocity.z)


def _float_angles(packet, head_field: str) -> tuple[float | None, float | None, float | None]:
    rotation = getattr(packet, "rot", None)
    return tuple(None if angle is None else float(angle) for angle in (
        getattr(rotation, "x", None), getattr(rotation, "y", None), getattr(packet, head_field, None),
    ))


def _player_rotation(packet) -> _PlayerRotation | None:
    rotation = getattr(packet, "rot", None)
    if rotation is None:
        return None
    pitch, yaw, head_yaw = float(rotation.x), float(rotation.y), float(packet.y_head_rot)
    # A turn can relay the new head heading with the previous pitch and yaw.
    if not all(map(math.isfinite, (pitch, yaw, head_yaw))) or math.remainder(yaw - head_yaw, 360):
        return None
    return pitch, yaw
_PAINTING = "minecraft:painting"


def _painting_snapshot(packet) -> PaintingSnapshot:
    return PaintingSnapshot(
        int(packet.entity_id), int(packet.runtime_id),
        (float(packet.pos.x), float(packet.pos.y), float(packet.pos.z)),
        int(packet.dir), str(packet.motif),
    )


class Entities:
    def __init__(self, packets, *, item_names: dict[int, str] | None = None,
                 own_runtime_id: int | None = None, own_entity_id: int | None = None,
                 own_uuid: UUID | None = None):
        self.packets = packets
        self.actors = ActorIndex(packets.protocol, own_runtime_id, own_entity_id, own_uuid, self._sync_reader_end)
        self._retired_snapshot = None
        self._own_shield_asserted = False
        self._unresolved_ride_epoch = 0
        self._unresolved_ride_changes: deque[tuple[int, int]] = deque(maxlen=128)
        self._equipment_removals: deque[tuple[int, int]] = deque(maxlen=128)

        self._game_mode = lambda: None
        self.roster = PlayerRoster(self._require_live)
        self._item_names = dict(item_names or {})
        def events(validate, activity, **options):
            stream = _ActorEvents(validate, activity, **options)
            self.actors.streams.append(stream)
            return stream

        self._movements: _ActorEvents[EntityMovementUpdate] = events(lambda _: self._require_live(),
            "waiting for entity movement")
        self.equipment_events: _ActorEvents[PlayerEquipmentSnapshot] = events(
            self._require_equipment_target, None, missing="remote player is no longer observed")
        self.swing_events: _ActorEvents[EntitySwing] = events(self._require_known_actor_target,
            "waiting for an entity swing")
        self.actor_equipment_events: _ActorEvents[ActorEquipmentSnapshot] = events(self._require_actor_equipment_target,
            None)
        self.critical_effect_events: _ActorEvents[EntityCriticalEffect] = events(self._require_critical_effect_target,
            "waiting for an entity critical effect")
        self.health_events: _ActorEvents[EntityHealthEvent] = events(self._require_health_event_target,
            "waiting for an entity health event")
        self.actor_events: _ActorEvents[EntityActorEvent] = events(self._require_actor_event_target,
            "waiting for an entity actor event")
        self.attribute_events: _ActorEvents[EntityAttributeUpdate] = events(self._require_live_remote_target,
            "waiting for an entity attribute update")
        self.effect_events: _ActorEvents[EntityEffectUpdate] = events(self._require_live_remote_target,
            "waiting for an entity effect update")
        self.visible_effect_events: _ActorEvents[EntityVisibleEffectUpdate] = events(self._require_confirmed_remote_entity,
            "waiting for a visible effect change")
        self.metadata_events: _ActorEvents[EntityMetadataUpdate] = events(self._require_metadata_target,
            "observing entity metadata")
        self.crouch_events: _ActorEvents[EntityState] = events(self._require_remote_player_target,
            "waiting for an entity crouch change")
        self.sleep_events: _ActorEvents[EntityState] = events(self._require_remote_player_target,
            "waiting for an entity sleep change")
        self.item_use_events: _ActorEvents[EntityState] = events(self._require_remote_player_target,
            "waiting for an entity item use change")
        self.name_tag_events: _ActorEvents[EntityState] = events(self._require_confirmed_remote_entity,
            "waiting for an entity name tag change")
        self.attached_firework_events: _ActorEvents[EntityState] = events(self._require_firework_target,
            "waiting for an attached firework")
        self.shield_block_events: _ActorEvents[ShieldBlockEvent] = events(self._require_shield_target,
            "waiting for a shield block")
        def observe(activity):
            return events(lambda _: self._require_live(), activity)

        self._lifecycle = observe("observing actor lifetimes")
        self.glides = observe("observing glides")
        self.spawns = events(lambda _, kind=None: self._require_live(), "waiting for a spawn")
        self.removals = observe("waiting for a removal")
        self.motion_reports = observe("waiting for a movement packet")
        self._drops: _ActorEvents[EntityState] = events(lambda _: self._require_live(), "waiting for a drop")
        self.pickups: _ActorEvents[ItemPickup] = events(lambda _: self._require_live(), "waiting for a pickup")
        self._own_ride_epoch = 0
        self._links: _ActorEvents[VehicleLinkChange] = observe("observing vehicle links")
        self._unsubscribe = None
        self._unsubscribe_reader_end = None

    def _clear_actors(self):
        # Roster membership outlives actors in one dimension.
        self._equipment_removals.clear()
        self.actors.clear()
        self._unresolved_ride_changes.clear()

    def snapshot(self) -> tuple[EntityState, ...]:
        """Snapshot actors observed since subscription; not a world entity scan."""
        return self._retired_snapshot if self.actors.closed else tuple(actor.state for actor in self.actors.live.values())

    def get(self, runtime_id: int) -> EntityState | None:
        if self.actors.closed:
            return next((state for state in self._retired_snapshot if state.runtime_id == runtime_id), None)
        return self.actors.state(runtime_id)

    def _equipment_removal_cursor(self):
        return self._equipment_removals[-1][0] if self._equipment_removals else 0

    def _equipment_removal_may_match(self, since, entity_id):
        removals = self._equipment_removals
        # A gap means this appearance may already have been removed before its identity was known.
        return bool(removals) and (since + 1 < removals[0][0] or any(
            cursor > since and removed == entity_id for cursor, removed in removals
        ))

    def drops(self) -> tuple[EntityState, ...]:
        return tuple(state for state in self.snapshot()
                     if state.actor_type == "minecraft:item")

    def start(self) -> None:
        self._unsubscribe = self.packets.subscribe_raw(self._on_packet)
        subscribe_reader_end = getattr(self.packets, "subscribe_reader_end", None)
        if subscribe_reader_end is not None:
            self._unsubscribe_reader_end = subscribe_reader_end(self._end_session)

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._end_session()
        self.roster.members.clear()

    def _end_session(self, _cause: Exception | None = None) -> None:
        if self.actors.closed:
            return
        # A final public report survives close; it is never live actor authority.
        self._retired_snapshot = self.snapshot()
        self.actors.closed = True
        self.roster.end(_cause)
        for events in self.actors.streams:
            if events is not self._links:
                events.end(ConnectionError, "entity session is closed", _cause)
        self._own_shield_asserted = False
        self._clear_actors()
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
            self._unsubscribe_reader_end = None
        try:
            self._clear_links()
        finally:
            self._links.end(ConnectionError, "entity session is closed", _cause)

    def _associate_player_list_actor(
        self, player: PlayerListEntry, runtime_id: int | None,
        lifecycle_events: list[EntityLifecycleEvent] | None,
    ) -> None:
        if runtime_id is None or (state := self.get(runtime_id)) is None:
            return
        entity_id = player.entity_id
        if not entity_id:
            # A roster entry without a unique ID supplies no new entity identity.
            return
        actor = self.actors.live[runtime_id]
        since = actor.unlisted_since
        if since is not None and self._equipment_removal_may_match(since, entity_id):
            self._forget_runtime(runtime_id, lifecycle_events=lifecycle_events)
            return
        feet = self.actors.player_feet(runtime_id)
        changes = self._unresolved_ride_changes
        if feet is not None and not state.entity_id and changes:
            observed_epoch = feet.ride_epoch
            # A late identity can expose a ride after the foot observation.
            # If older changes have expired, that interval is unverified.
            if (observed_epoch + 1 < changes[0][0] or any(
                epoch > observed_epoch and rider == entity_id for epoch, rider in changes
            )):
                feet = None
        if actor.player_view is None and actor.unique_id is None and state.entity_id == entity_id:
            # Repeating an unverified claim neither renews nor retires the binding.
            return
        if actor.player_view is None or actor.unique_id not in (None, entity_id):
            # Do not mutate the old binding into a new identity. A held
            # movement, pickup or interaction capability must expire here.
            if actor.unique_id is not None:
                self._forget_links(actor.unique_id)
                if self.actors.closed:
                    return
            self._forget_runtime(runtime_id, lifecycle_events=lifecycle_events)
            state = EntityState(entity_id, runtime_id, _PLAYER, state.position, name=state.name)
            self.actors.install(_ActorInstance(state, False, player_uuid=player.uuid), None, lifecycle_events)
            return

        self.actors.claim(actor, entity_id, lifecycle_events, "identity_invalidated")
        actor.unlisted_since = None
        actor.update(entity_id=entity_id)
        actor.player_feet = None if entity_id in self.actors.rides else feet
        if actor.player_equipment is not None and actor.player_equipment.entity_id is None:
            actor.player_equipment = replace(actor.player_equipment, entity_id=entity_id)

    def subscribe_entity_lifecycle(self, callback: Callable[[EntityLifecycleEvent], None]) -> Callable[[], None]:
        return self._lifecycle.subscribe(callback)

    def _require_remote_player_target(self, runtime_id: int | None) -> None:
        self._require_live()
        if runtime_id is not None and self.actors.player_view(runtime_id) is None:
            raise LookupError("remote player is not currently observed")

    def _require_known_actor_target(self, runtime_id: int | None) -> None:
        self._require_live()
        if runtime_id is not None and runtime_id != self.actors.own_runtime_id and runtime_id not in self.actors.live:
            raise LookupError("entity is not currently observed")

    def _require_critical_effect_target(self, runtime_id: int | None, kind: EntityCriticalEffectKind | None = None) -> None:
        if kind not in (None, "critical", "magic_critical"):
            raise ValueError("kind must be 'critical' or 'magic_critical'")
        self._require_known_actor_target(runtime_id)

    def _require_health_event_target(self, runtime_id: int | None, kind: EntityHealthEventKind | None = None) -> None:
        self._require_live()
        if kind not in (None, "hurt", "death"):
            raise ValueError("kind must be 'hurt' or 'death'")
        self._require_remote_event_target(runtime_id)

    def _require_remote_event_target(self, runtime_id: int | None) -> None:
        if runtime_id is not None and (runtime_id == self.actors.own_runtime_id or runtime_id not in self.actors.live):
            raise LookupError("remote entity is not currently observed")

    def _require_actor_event_target(self, runtime_id: int | None, event_id: int | None = None) -> None:
        self._require_live()
        if event_id is not None and (
            isinstance(event_id, bool) or not isinstance(event_id, int) or not 0 <= event_id <= 255
        ):
            raise ValueError("event_id must be an integer between 0 and 255")
        self._require_remote_event_target(runtime_id)

    def _require_confirmed_remote_entity(self, runtime_id: int | None) -> None:
        self._require_live()
        if runtime_id is not None and not self.actors.is_confirmed_remote_entity(runtime_id):
            raise LookupError("remote entity is not currently observed")

    def _require_metadata_target(self, runtime_id):
        self._require_live()
        if runtime_id is not None and self.actors.metadata_instance(runtime_id) is None:
            raise LookupError("remote entity is not currently observed")

    def _require_firework_target(self, runtime_id):
        self._require_live()

    def _require_shield_target(self, runtime_id):
        self._require_remote_player_target(None if runtime_id == self.actors.own_runtime_id else runtime_id)

    def _require_live_remote_target(self, runtime_id):
        self._require_live()
        self._require_remote_event_target(runtime_id)

    def _shield_block_edge(self, runtime_id: int, metadata, binding) -> bool:
        if runtime_id != self.actors.own_runtime_id and self.actors.player_view(runtime_id) is None:
            return False
        word = next((int(entry.payload.value) for entry in reversed(metadata)
                     if entry.id == 92 and isinstance(entry.payload, binding.DataItemInt64Payload)), None)
        if word is None:
            return False
        flag = binding.ActorFlags.BLOCKED_USING_SHIELD
        asserted = _player_flag((None, word), flag)
        if runtime_id == self.actors.own_runtime_id:
            previous, self._own_shield_asserted = self._own_shield_asserted, asserted
        else:
            previous = _player_flag(self.actors.player_view(runtime_id).flags, flag)
        return asserted and not previous

    def _observe_animation(self, raw: RawPacket) -> None:
        if not self.swing_events and not self.critical_effect_events:
            return
        protocol = self.packets.protocol
        try:
            packet = protocol.decode(raw)
            source = getattr(packet, "swing_source", None)
        except DecodeError as error:
            if not self.swing_events or error.path != ("swing_source",) or error.reason != "unknown value":
                return
            decoded = _decode_unknown_swing_source(protocol, raw)
            if decoded is None:
                return
            packet, source = decoded
        actions = protocol.binding.AnimatePacket.Action
        action = packet.action
        if action == actions.SWING and self.swing_events:
            runtime_id = int(packet.runtime_id)
            event = EntitySwing(
                runtime_id, self.actors.bound_entity_id(runtime_id), self.get(runtime_id),
                source, getattr(packet, "hand_slot", None),
            )
            self.swing_events.publish(event, runtime_id, "entity swing observer failed")
            return

        if not self.critical_effect_events:
            return
        kind: EntityCriticalEffectKind
        if action == actions.CRITICAL_HIT:
            kind = "critical"
        elif action == actions.MAGIC_CRITICAL_HIT:
            kind = "magic_critical"
        else:
            return

        runtime_id = int(packet.runtime_id)
        entity = None if runtime_id == self.actors.own_runtime_id else self.get(runtime_id)
        effect = EntityCriticalEffect(
            kind, runtime_id, self.actors.bound_entity_id(runtime_id), entity, float(packet.data),
        )
        self.critical_effect_events.publish(effect, runtime_id,
                                      "entity critical effect observer failed", kind=kind)

    def _observe_actor_event(self, raw: RawPacket) -> None:
        protocol = self.packets.protocol
        packet = protocol.decode(raw)
        runtime_id = int(packet.runtime_id)
        actor = self.actors.live.get(runtime_id)
        if runtime_id == self.actors.own_runtime_id or actor is None:
            return
        state = actor.state

        event_id = packet.event_id
        types = protocol.binding.ActorEvent
        instance = self.actors.live.get(runtime_id)
        if event_id == types.DEATH and instance is not None:
            instance.death_observed = True
        actor_event_observers = self.actor_events.audience()
        if self.health_events:
            kind: EntityHealthEventKind | None = None
            if event_id == types.HURT:
                kind = "hurt"
            elif event_id == types.DEATH:
                kind = "death"
            if kind is not None:
                self.health_events.publish(EntityHealthEvent(kind, state), runtime_id,
                                              "entity health observer failed", kind=kind)
        if actor_event_observers and self.actors.live.get(runtime_id) is instance and not self.actors.closed:
            pos = getattr(packet, "fire_at_position", None)
            fire_at_position = None if pos is None else (float(pos.x), float(pos.y), float(pos.z))
            event = EntityActorEvent(state, event_id, int(packet.data), fire_at_position)
            self.actor_events.publish(event, runtime_id, "entity actor event observer failed",
                                      kind=event_id, audience=actor_event_observers)

    def _observe_attribute_update(self, raw: RawPacket) -> None:
        packet = self.packets.protocol.decode(raw)
        runtime_id = int(packet.runtime_id)
        actor = self.actors.live.get(runtime_id)
        if runtime_id == self.actors.own_runtime_id or actor is None:
            return
        state = actor.state

        updated: dict[str, EntityAttribute] = {}
        for attribute in packet.attribute_data:
            name = str(attribute.name)
            updated[name] = EntityAttribute(
                name, float(attribute.min_value), float(attribute.current_value), float(attribute.max_value),
                default_min_value=getattr(attribute, "default_min_value", None),
                default_value=float(attribute.default_value),
                default_max_value=getattr(attribute, "default_max_value", None),
                modifiers=tuple(EntityAttributeModifier(
                    str(modifier.id), str(modifier.name), float(modifier.amount),
                    int(modifier.operation), int(modifier.operand), bool(modifier.serialize),
                ) for modifier in getattr(attribute, "modifiers", ())),
            )
        if updated:
            attributes = {attribute.name: attribute for attribute in state.attributes}
            attributes.update(updated)
            state = actor.update(attributes=tuple(attributes.values()))
        if self.attribute_events:
            event = EntityAttributeUpdate(state, tuple(updated), int(packet.tick))
            self.attribute_events.publish(event, runtime_id,
                                          "entity attribute observer failed")

    def _observe_effect_update(self, raw: RawPacket) -> None:
        protocol = self.packets.protocol
        packet = protocol.decode(raw)
        runtime_id = int(packet.runtime_id)
        actor = self.actors.live.get(runtime_id)
        if runtime_id == self.actors.own_runtime_id or actor is None:
            return
        state = actor.state

        events = protocol.binding.MobEffectPacket.Event
        action: Literal["add", "update", "remove"]
        match packet.event_id:
            case events.ADD:
                action = "add"
            case events.UPDATE:
                action = "update"
            case events.REMOVE:
                action = "remove"
            case _:
                return

        effect = _effect_from_packet(packet)
        effects = {entry.id: entry for entry in state.status_effects}
        if action == "remove":
            effects.pop(effect.id, None)
        else:
            effects[effect.id] = effect
        state = actor.update(status_effects=tuple(effects[key] for key in sorted(effects)))
        if self.effect_events:
            event = EntityEffectUpdate(state, action, effect, int(packet.tick))
            self.effect_events.publish(event, runtime_id, "entity effect observer failed")

    def _require_equipment_target(self, runtime_id: int) -> None:
        self._require_live()
        if self.actors.equipment_for(runtime_id) is None:
            raise LookupError("remote player is not currently observed")

    def _publish_player_equipment(
        self, previous: PlayerEquipmentSnapshot, current: PlayerEquipmentSnapshot,
    ) -> None:
        actor = self.actors.live.get(current.runtime_id)
        if actor is not None and actor.player_equipment is previous and current != previous:
            actor.player_equipment = current
            self.equipment_events.publish(current, current.runtime_id, "player equipment observer failed")

    def _require_actor_equipment_target(self, runtime_id: int) -> None:
        self._require_live()
        if self.actors.nonplayer_actor(runtime_id) is None:
            raise LookupError("non-player actor is not currently observed")

    def _publish_actor_equipment(
        self, runtime_id: int, instance: _ActorInstance, *, startup: bool, **slots: HeldItemStack | None,
    ) -> None:
        previous = instance.equipment
        if previous is None:
            state = self.actors.live[runtime_id].state
            current = ActorEquipmentSnapshot(runtime_id, state.entity_id, state.actor_type, **slots)
        else:
            current = replace(previous, **slots)
        if current != previous:
            instance.equipment = current
            if not startup:
                self.actor_equipment_events.publish(current, runtime_id,
                                              "actor equipment observer failed")

    def _bind_drop(self, drop: EntityState) -> PendingItemPickup | None:
        """Bind this observation before any wait, including movement lock acquisition."""
        instance = self.actors.actor_instance(drop.runtime_id)
        if instance is None or self.actors.own_runtime_id is None or drop.actor_type != "minecraft:item":
            return None
        pending = PendingItemPickup(drop, self.actors.own_runtime_id, self.actors.bound_entity_id(self.actors.own_runtime_id),
                                    self, instance, self.actors.dimension_epoch)
        return pending if pending.live_item is not None else None

    def _apply_boat_correction(self, state: EntityState, packet) -> None:
        actor = self.actors.live.get(state.runtime_id)
        if actor is None or not state.same_actor(actor.state):
            return
        actor.update(
            position=(float(packet.pos.x), float(packet.pos.y), float(packet.pos.z)),
            boat_rotation=(float(packet.vehicle_rotation.x), float(packet.vehicle_rotation.y)),
            boat_velocity=(float(packet.pos_delta.x), float(packet.pos_delta.y), float(packet.pos_delta.z)),
        )

    def _vehicle_link(self, rider: int, vehicle: int, role: Literal["RIDING", "PASSENGER"]) -> VehicleLink:
        return VehicleLink(vehicle, rider, role, self.actors.actor_runtime_id(vehicle), self.actors.actor_runtime_id(rider))

    def vehicle_links(self) -> tuple[VehicleLink, ...]:
        self._sync_reader_end()
        return tuple(self._vehicle_link(rider, vehicle, role) for rider, (vehicle, role) in self.actors.rides.items())

    def vehicle(self) -> VehicleLink | None:
        self._sync_reader_end()
        rider = self.actors.own_entity_id
        if rider is None or rider not in self.actors.rides:
            return None
        return self._vehicle_link(rider, *self.actors.rides[rider])

    @property
    def _own_unmounted_epoch(self) -> int | None:
        """Identify the current interval in which the local actor has no observed ride."""
        self._sync_reader_end()
        if self.actors.closed or self.actors.own_entity_id in self.actors.rides:
            return None
        return self._own_ride_epoch

    def subscribe_vehicle_links(
        self, callback: Callable[[VehicleLinkChange], None], *,
        rider_entity_id: int | None, vehicle_entity_id: int | None,
    ) -> Callable[[], None]:
        def observe(change: VehicleLinkChange) -> None:
            if rider_entity_id is not None and change.rider_entity_id != rider_entity_id:
                return
            if vehicle_entity_id is not None and all(
                link is None or link.vehicle_entity_id != vehicle_entity_id for link in (change.before, change.after)
            ):
                return
            callback(change)

        return self._links.subscribe(observe)

    def _report_link(self, rider, previous, ride, reason):
        if self._links:
            before = None if previous is None else self._vehicle_link(rider, *previous)
            after = None if ride is None else self._vehicle_link(rider, *ride)
            self._links.publish(VehicleLinkChange(rider, before, after, reason), None, "vehicle link observer failed")

    def _set_ride(self, rider: int, ride: _Ride | None, reason: Literal["link", "unobserved"]) -> None:
        previous = self.actors.rides.get(rider)
        if previous == ride:
            return
        if ride is None:
            del self.actors.rides[rider]
        else:
            self.actors.rides[rider] = ride
        if rider == self.actors.own_entity_id:
            self._own_ride_epoch += 1
        else:
            runtime_id = self.actors.actor_runtime_id(rider)
            if runtime_id is not None:
                instance = self.actors.live.get(runtime_id)
                if instance is not None:
                    instance.lose_footing()
                state = self.get(runtime_id)
                if state is not None and state.actor_type in ("minecraft:item", _VILLAGER):
                    self.actors.set_cursor_body(runtime_id, None)
            else:
                self._unresolved_ride_epoch += 1
                self._unresolved_ride_changes.append((self._unresolved_ride_epoch, rider))
                # The spawn can identify this view before the roster binds its entity ID.
                instance = self.actors.by_id(rider)
                if instance is not None and instance.player_view is not None:
                    instance.player_view = replace(instance.player_view, rotation=None)
                    instance.lose_footing()
        self._report_link(rider, previous, ride, reason)

    def _observe_link(self, link) -> None:
        if self.actors.closed:
            return
        types = self.packets.protocol.binding.ActorLinkType
        vehicle, rider = int(link.a), int(link.b)
        if link.type == types.RIDING:
            self._set_ride(rider, (vehicle, "RIDING"), "link")
        elif link.type == types.PASSENGER:
            self._set_ride(rider, (vehicle, "PASSENGER"), "link")
        elif link.type == types.NONE:
            current = self.actors.rides.get(rider)
            if current is not None and current[0] == vehicle:
                self._set_ride(rider, None, "link")

    def _forget_links(self, entity_id: int) -> None:
        for rider, (vehicle, _) in tuple(self.actors.rides.items()):
            if rider == entity_id or vehicle == entity_id:
                self._set_ride(rider, None, "unobserved")

    def _clear_links(self) -> None:
        rides, self.actors.rides = self.actors.rides, {}
        if self.actors.own_entity_id in rides:
            self._own_ride_epoch += 1
        for rider, ride in rides.items():
            self._report_link(rider, ride, None, "unobserved")

    def _sync_reader_end(self) -> None:
        # Raw read waiters can resume before the reader's done callback runs.
        if self._unsubscribe_reader_end is not None:
            reader = self.packets._reader_task
            if reader is not None and reader.done():
                self._end_session()

    def _require_live(self) -> None:
        self._sync_reader_end()
        if self.actors.closed:
            raise ConnectionError("entity session is closed")

    async def dismount(self) -> None:
        self._require_live()
        link = self.vehicle()
        if link is None or link.vehicle_runtime_id is None:
            raise RuntimeError("the player is not riding a vehicle the client knows")
        packet = self.packets.protocol.binding.InteractPacket
        await self.packets.send(packet(action=packet.Action.STOP_RIDING, target_id=link.vehicle_runtime_id, pos=None))

    def _forget_runtime(self, runtime_id, *, lifecycle_events, reason="identity_invalidated"):
        if runtime_id == self.actors.own_runtime_id:
            self.actors.own_cursor_body = None
            self._own_shield_asserted = False
        self.actors.retire(runtime_id, lifecycle_events, reason)

    def _record(self, state: EntityState, *, player_uuid=None, player_feet=None,
                unlisted_entity_id=None, identity_matches=True, spawn_metadata=(), lifecycle_events=None):
        """A spawn always issues a fresh instance, even if both IDs are reused."""
        runtime_id = state.runtime_id
        entity_id = (state.entity_id or unlisted_entity_id) if identity_matches else None
        previous = self.actors.live.get(runtime_id)
        if previous is not None and previous.unique_id and previous.unique_id != entity_id:
            self._forget_links(previous.unique_id)
        if self.actors.closed:
            return None
        if runtime_id == self.actors.own_runtime_id:
            self.actors.own_cursor_body = None
            self._own_shield_asserted = False
        actor = _ActorInstance(
            state, state.actor_type in _ACTOR_SPAWN_FEET_TYPES and entity_id not in self.actors.rides,
            player_uuid=player_uuid, player_feet=None if entity_id in self.actors.rides else player_feet,
            metadata=_merge_entity_metadata(_EMPTY_METADATA, spawn_metadata)
            if identity_matches and runtime_id != self.actors.own_runtime_id else _EMPTY_METADATA,
        )
        self.actors.install(actor, entity_id, lifecycle_events)
        if lifecycle_events is not None:
            lifecycle_events.append(EntityLifecycleEvent("entered", state, "spawn_packet"))
        return actor

    def _item_state(self, packet) -> EntityState:
        item = _stack_snapshot(packet.item)
        network_id = item.item_id
        return EntityState(
            int(packet.id), int(packet.runtime_id), "minecraft:item",
            (float(packet.pos.x), float(packet.pos.y), float(packet.pos.z)),
            self._item_names.get(network_id, f"#{network_id}"),
            item.count, network_id,
            is_from_fishing=bool(getattr(packet, "is_from_fishing", False)),
            name_tag=_actor_name_tag(getattr(getattr(packet, "data", None), "data", ()), self.packets.protocol.binding),
            reported_velocity=_spawn_velocity(packet),
            item_stack=item,
        )

    def _apply_actor_metadata(self, raw, *, startup):
        b = self.packets.protocol.binding
        packet = self.packets.protocol.decode(raw)
        runtime_id = int(packet.id)
        metadata = packet.packed_items.data
        metadata_instance = self.actors.metadata_instance(runtime_id)
        if metadata_instance is not None:
            metadata_instance.metadata = _merge_entity_metadata(metadata_instance.metadata, metadata)
            if metadata_instance.envelope_at is not None:
                words = tuple(report.value if report is not None and report.type_id == 7 else None
                              for report in (metadata_instance.metadata.get(0), metadata_instance.metadata.get(92)))
                if not _cursor_pose(_CursorBody(flags=words,
                        riding_block=metadata_instance.riding_block), b, standing=True, allow_baby=True):
                    metadata_instance.envelope_at = None
        shield = self._shield_block_edge(runtime_id, metadata, b)
        instance = self.actors.live.get(runtime_id)
        state = None if instance is None else instance.state
        changes = {}
        confirmed_remote_entity = self.actors.is_confirmed_remote_entity(runtime_id)
        if state is not None and confirmed_remote_entity and state.actor_type == _PLAYER:
            hidden = _armor_hidden_metadata(metadata, self.packets.protocol, state.armor_hidden)
            if hidden != state.armor_hidden:
                changes["armor_hidden"] = hidden
        if state is not None and confirmed_remote_entity:
            name_tag = _actor_name_tag(metadata, b)
            if name_tag is not None and name_tag != state.name_tag:
                changes["name_tag"] = name_tag
        if state is not None and state.actor_type == _WOLF:
            owner = _owner_entity_id(metadata, b, state.owner_entity_id)
            sitting = _wolf_sitting(metadata, b, state.sitting)
            if owner != state.owner_entity_id or sitting != state.sitting:
                changes.update(owner_entity_id=owner,sitting=sitting)
        elif state is not None and state.actor_type == _VILLAGER:
            tier, experience = _villager_trade_progress(metadata, b, state.trade_tier, state.trade_experience)
            if tier != state.trade_tier or experience != state.trade_experience:
                changes.update(trade_tier=tier,trade_experience=experience)
        elif (state is not None and state.actor_type == _LLAMA and confirmed_remote_entity
              and self.packets.protocol.number == 2225):
            instance.llama_inventory = _llama_inventory(metadata, b, instance.llama_inventory or _LlamaInventory())
        elif (state is not None and state.actor_type in _CLIMATE_VARIANT_TYPES and metadata_instance is not None
              and self.packets.protocol.number == 2225):
            metadata_instance.climate_variant = _cow_pig_climate_variant(
                packet.synched_properties, metadata_instance.climate_variant,
            )
        if state is not None and confirmed_remote_entity:
            visible_effects = _visible_effects_value(metadata, b)
            if visible_effects is not None and visible_effects != state.visible_effects_value:
                changes["visible_effects_value"] = visible_effects
        body = self.actors.cursor_body_for(runtime_id)
        if body is not None:
            body = _cursor_body(metadata, b, body)
            actor_type = state.actor_type
            if ((actor_type == "minecraft:item" and _player_flag(body.flags, b.ActorFlags.RIDING))
                    or (actor_type == _VILLAGER and not _is_standing_villager_body(body, b))):
                # Returning to a supported pose does not establish a new feet reference.
                if actor_type == "minecraft:item":
                    instance.item_grounded = False
                self.actors.set_cursor_body(runtime_id, None)
            else:
                self.actors.set_cursor_body(runtime_id, body)
                if (actor_type == _ARMOR_STAND and metadata_instance is not None
                        and not _is_standing_armor_stand(body, metadata_instance.metadata, b)):
                    metadata_instance.feet_known = False
                if actor_type in _CURSOR_BODY_TYPES:
                    if (not _cursor_pose(body, b, standing=True)
                            or (self.packets.protocol.number == 2259 and actor_type in _CURSOR_2259_GROUND_TYPES
                                and (body.size != _STANDING_CURSOR_SIZES[actor_type] or body.scale != 1.0))):
                        if actor_type == _COW:
                            instance.cow_view_feet_known = False
                        else:
                            instance.feet_known = False
                    if actor_type == _PIG and not _cursor_pose(body, b, standing=True, allow_baby=True):
                        instance.pig_spawn_feet_known = False
        view = self.actors.player_view(runtime_id)
        glide_started = False
        if view is not None:
            words = _player_flag_words(metadata, b, view.flags)
            previous = state
            sleeping = _player_sleeping(metadata, b)
            if sleeping is None:
                sleeping = previous.sleeping
            # Pose metadata invalidates the anchor but cannot establish a new one.
            unsupported = _unsupported_view_pose(words, b)
            if unsupported:
                instance.player_feet = None
            unsupported_geometry = unsupported or _unsupported_player_geometry(words, sleeping, b)
            instance.player_view = replace(
                view, rotation=None if unsupported_geometry else view.rotation, flags=words,
                ordinary_move=view.ordinary_move and not unsupported_geometry,
            )
            gliding, sneaking = _player_posture(words, b)
            using_item = _player_using_item(words, b)
            if gliding is None:
                gliding, sneaking = previous.gliding, previous.sneaking
            if using_item is None:
                using_item = previous.using_item
            if (gliding != previous.gliding or sneaking != previous.sneaking
                    or sleeping != previous.sleeping or using_item != previous.using_item):
                changes.update(gliding=gliding,sneaking=sneaking,sleeping=sleeping,using_item=using_item)
                glide_started = previous.gliding is False and gliding

        # Commit one immutable snapshot and bind all recipients before
        # callbacks can change subscriptions or replace the actor.
        notifications = []
        if changes:
            previous = state
            state = instance.update(**changes)
            for key, stream, label in (
                ("sneaking", self.crouch_events, "crouch"),
                ("sleeping", self.sleep_events, "sleep"),
                ("using_item", self.item_use_events, "item use"),
            ):
                old = getattr(previous, key)
                if old is not None and old != getattr(state, key) and not (startup and key == "using_item"):
                    notifications.append((stream, stream.audience(), state, "entity " + label))
        if not startup:
            if shield and self.shield_block_events:
                edge = ShieldBlockEvent(runtime_id, self.actors.bound_entity_id(runtime_id), int(packet.tick))
                notifications.append((self.shield_block_events, self.shield_block_events.audience(), edge, "shield block"))
            if "visible_effects_value" in changes:
                event = EntityVisibleEffectUpdate(state, int(packet.tick))
                notifications.append((self.visible_effect_events, self.visible_effect_events.audience(), event, "visible effect"))
            if "name_tag" in changes:
                notifications.append((self.name_tag_events, self.name_tag_events.audience(), state, "entity name tag"))
            if metadata_instance is not None and self.metadata_events:
                event = EntityMetadataUpdate(state, int(packet.tick), tuple(int(entry.id) for entry in metadata),
                                             metadata_instance.metadata)
                notifications.append((self.metadata_events, self.metadata_events.audience(), event, "entity metadata"))
        if glide_started:
            self.glides.publish(state, runtime_id, "entity glide observer failed")
        for stream, recipients, event, label in notifications:
            if self.actors.closed or self.actors.live.get(runtime_id) is not instance:
                break
            stream.publish(event, runtime_id, label + " observer failed", audience=recipients)

    def _observe_roster(self, raw, lifecycle_events, startup):
        packet = self.packets.protocol.decode(raw)
        roster = self.roster
        audience = roster.updates.audience()
        changes = player_changes(packet)
        for change in changes:
            if self.actors.closed:
                return
            runtime_id = self.actors.player_runtime(change.uuid)
            previous = roster.members.get(change.uuid)
            if change.player is not None:
                current = roster.add(change.player, self.actors.live.get(runtime_id))
                self._associate_player_list_actor(current, runtime_id, lifecycle_events)
            else:
                current = roster.members.pop(change.uuid, None)
                if current is not None and (runtime_id is None or self.actors.runtime(current.entity_id) == runtime_id):
                    self._forget_links(current.entity_id)
                if runtime_id is not None:
                    self._forget_runtime(runtime_id, lifecycle_events=lifecycle_events, reason="roster_removed")
            if not startup and current is not None:
                roster.applied(previous, current, removed=change.player is None)
        if changes:
            roster.updates.publish(changes, None, "roster observer failed", audience=audience)

    def _spawn_player(self, raw, lifecycle_events, startup):
        b = self.packets.protocol.binding
        player = self.packets.protocol.decode(raw)
        for link in player.links:
            self._observe_link(link)
        runtime_id = int(player.runtime_id)
        if runtime_id == self.actors.own_runtime_id:
            return
        player_uuid = player.uuid
        listed = self.roster.members.get(player_uuid)
        position = (float(player.pos.x), float(player.pos.y), float(player.pos.z))
        metadata = getattr(getattr(player, "unpack", None), "data", ())
        entity_id = int(getattr(getattr(player, "abilities_data", None), "target_player", 0) or 0)
        listed_id = listed.entity_id if listed is not None else 0
        identity_matches = not entity_id or not listed_id or entity_id == listed_id
        words = _player_flag_words(metadata, b) if identity_matches else (None, None)
        gliding, sneaking = _player_posture(words, b)
        sleeping = _player_sleeping(metadata, b) if identity_matches else None
        feet = None
        riding_block = getattr(player, "passenger_of_block_data", None) is not None
        if not riding_block and not _unsupported_view_pose(words, b):
            feet = _PlayerFeet(position, self._unresolved_ride_epoch, "feet")
        pitch, yaw, head_yaw = map(_last_angle, _float_angles(player, "y_head_rot")) if identity_matches else (
            None, None, None,
        )
        actor = self._record(EntityState(
            listed_id, runtime_id, _PLAYER, position, name=str(player.name), gliding=gliding, sneaking=sneaking,
            sleeping=sleeping,
            visible_effects_value=_visible_effects_value(metadata, b) if identity_matches else None,
            pitch=pitch, yaw=yaw, head_yaw=head_yaw,
            name_tag=_actor_name_tag(metadata, b) if identity_matches else None,
            reported_velocity=_spawn_velocity(player) if identity_matches else None,
            using_item=_player_using_item(words, b),
            armor_hidden=_armor_hidden_metadata(metadata, self.packets.protocol) if identity_matches else None,
        ), player_uuid=player_uuid, player_feet=feet,
            unlisted_entity_id=entity_id if entity_id and not listed_id else None,
            identity_matches=identity_matches, spawn_metadata=metadata, lifecycle_events=lifecycle_events)
        if actor is None:
            return
        mode = getattr(player, "player_game_type", None)
        if getattr(self.packets.protocol, "number", None) == 2225:
            self.actors.set_cursor_body(runtime_id, _cursor_body(metadata, b))
        if identity_matches:
            spawn_entity_id = actor.unique_id
            if spawn_entity_id is None:
                actor.unlisted_since = self._equipment_removal_cursor()
            actor.player_equipment = PlayerEquipmentSnapshot(
                runtime_id, spawn_entity_id, str(player.name),
                main_hand=_stack_snapshot(getattr(player, "carried_item", None)),
            )
            rotation = None
            geometry_anchor = feet is not None and not _unsupported_player_geometry(words, sleeping, b)
            if spawn_entity_id not in self.actors.rides and geometry_anchor:
                rotation = _player_rotation(player)
            actor.player_view = _PlayerView(
                rotation, words,
                ordinary_move=geometry_anchor and mode != b.GameType.SPECTATOR,
                riding_block=riding_block,
                game_mode=mode,
            )
        if (entity_id and entity_id != self.actors.own_entity_id and player_uuid != self.actors.own_uuid
                and mode in _EXPLICIT_GAME_MODES):
            if listed is None:
                actor.unlisted_game_mode = entity_id, mode
            elif listed_id == entity_id:
                self.roster.mode(listed, mode, startup=startup)

    def _spawn_actor(self, raw, lifecycle_events, startup):
        b = self.packets.protocol.binding
        firework = None
        actor = self.packets.protocol.decode(raw)
        runtime_id = int(actor.runtime_id)
        metadata = getattr(getattr(actor, "data", None), "data", ())
        owner = None
        if actor.actor_type in (_WOLF, "minecraft:fishing_hook"):
            owner = _owner_entity_id(metadata, b)
        trade_tier, trade_experience = (
            _villager_trade_progress(metadata, b) if actor.actor_type == _VILLAGER else (None, None)
        )
        attachment = None
        if actor.actor_type == _FIREWORK:
            # Fireworks use this metadata for the attached actor's unique ID.
            attachment = next((int(entry.payload.value) for entry in metadata
                               if int(entry.id) == int(b.ActorDataIDs.CUSTOM_DISPLAY)
                               and isinstance(entry.payload, b.DataItemInt64Payload)), None)
        is_boat = actor.actor_type == "minecraft:boat"
        spawn_attributes = getattr(actor, "attributes", ()) if runtime_id != self.actors.own_runtime_id else ()
        attributes: dict[str, EntityAttribute] = {}
        for attribute in spawn_attributes:
            name = str(attribute.name)
            attributes[name] = EntityAttribute(
                name, float(attribute.min_value), float(attribute.current_value), float(attribute.max_value),
            )
        pitch, yaw, head_yaw = map(_last_angle, _float_angles(actor, "y_head_rotation"))
        state = EntityState(
            int(actor.entity_id), runtime_id, actor.actor_type,
            (float(actor.pos.x), float(actor.pos.y), float(actor.pos.z)),
            owner_entity_id=owner,
            boat_rotation=(float(actor.rot.x), float(actor.rot.y)) if is_boat else None,
            boat_velocity=(float(actor.velocity.x), float(actor.velocity.y), float(actor.velocity.z))
            if is_boat else (0.0, 0.0, 0.0),
            attributes=tuple(attributes.values()),
            firework_attached_entity_id=None if attachment == -1 else attachment,
            visible_effects_value=_visible_effects_value(metadata, b) if runtime_id != self.actors.own_runtime_id else None,
            sitting=_wolf_sitting(metadata, b) if actor.actor_type == _WOLF else None,
            trade_tier=trade_tier,
            trade_experience=trade_experience,
            pitch=pitch, yaw=yaw, head_yaw=head_yaw,
            name_tag=_actor_name_tag(metadata, b),
            reported_velocity=_spawn_velocity(actor),
        )
        if (not startup and self.attached_firework_events and self.actors.own_entity_id
                and runtime_id != self.actors.own_runtime_id and state.firework_attached_entity_id == self.actors.own_entity_id):
            previous = self.get(runtime_id)
            if (previous is None or previous.actor_type != _FIREWORK or previous.entity_id != state.entity_id
                    or previous.firework_attached_entity_id != state.firework_attached_entity_id):
                firework = state, self.attached_firework_events.audience()
        instance = self._record(state, spawn_metadata=metadata, lifecycle_events=lifecycle_events)
        if instance is None:
            return
        if (actor.actor_type == _LLAMA and runtime_id != self.actors.own_runtime_id
                and self.packets.protocol.number == 2225):
            instance.llama_inventory = _llama_inventory(metadata, b)
        riding_block = getattr(actor, "passenger_of_block_data", None) is not None
        instance.riding_block = riding_block
        if (self.packets.protocol.number == 2259 and not riding_block and not actor.links
                and state.entity_id not in self.actors.rides and state.actor_type in vanilla_entity_dimensions()
                and all(map(math.isfinite, state.position))):
            instance.envelope_at = monotonic()
        if actor.actor_type in _ACTOR_SPAWN_FEET_TYPES and riding_block:
            instance.feet_known = False
        if ((actor.actor_type in _CURSOR_BODY_TYPES and self.packets.protocol.number == 2225)
                or (actor.actor_type in _CURSOR_2259_GROUND_TYPES and self.packets.protocol.number == 2259)):
            body = _cursor_body(
                metadata, b,
                _CursorBody(riding_block=riding_block and actor.actor_type in _BLOCK_RIDER_CURSOR_TYPES),
            )
            self.actors.set_cursor_body(runtime_id, body)
            if actor.actor_type in _CLIMATE_VARIANT_TYPES and runtime_id != self.actors.own_runtime_id:
                instance.climate_variant = _cow_pig_climate_variant(actor.synched_properties)
            standing = _cursor_pose(body, b, standing=True)
            if actor.actor_type == _COW:
                # Cow selection has a broader feet reference than its own view.
                instance.cow_view_feet_known = instance.feet_known and standing
            elif (not standing or (self.packets.protocol.number == 2259
                                   and (body.size != _STANDING_CURSOR_SIZES[actor.actor_type] or body.scale != 1.0
                                        or not _idle_ground_cursor_velocity(state.reported_velocity)))
                  or ((actor.actor_type == _CHICKEN or actor.actor_type in _HOSTILE_CURSOR_TYPES)
                                  and not _idle_ground_cursor_velocity(state.reported_velocity))):
                instance.feet_known = False
            if actor.actor_type == _PIG:
                instance.pig_spawn_feet_known = (not riding_block and _cursor_pose(body, b, standing=True, allow_baby=True)
                                                 and _idle_ground_cursor_velocity(state.reported_velocity))
        elif actor.actor_type == _ARMOR_STAND and self.packets.protocol.number == 2225:
            body = _cursor_body(metadata, b)
            self.actors.set_cursor_body(runtime_id, body)
            instance.feet_known = (
                not riding_block and not actor.links and state.entity_id not in self.actors.rides
                and _idle_ground_cursor_velocity(state.reported_velocity)
                and _is_standing_armor_stand(body, instance.metadata, b)
            )
        elif (actor.actor_type == _VILLAGER and self.packets.protocol.number == 2225
              and instance.feet_known and _idle_ground_cursor_velocity(state.reported_velocity)):
            # Only a fresh, ordinary spawn can establish a villager cursor anchor.
            body = _cursor_body(metadata, b)
            if _is_standing_villager_body(body, b):
                self.actors.set_cursor_body(runtime_id, body)
        if self.spawns:
            variants = [entry.payload for entry in metadata if int(entry.id) == int(b.ActorDataIDs.VARIANT)]
            variant = (int(variants[0].value) if len(variants) == 1
                       and isinstance(variants[0], b.DataItemIntPayload) else None)
            self.spawns.publish(EntitySpawn(state.entity_id, runtime_id, state.actor_type, state.position,
                                            variant=variant), runtime_id, "spawn observer failed", kind="actor")
        for link in actor.links:
            self._observe_link(link)
        return firework

    def _observe_block_passenger(self, raw):
        packet = self.packets.protocol.decode(raw)
        entity_id = int(packet.passenger)
        runtime_id = self.actors.runtime(entity_id)
        riding_block = packet.passenger_of_block_data is not None
        instance = self.actors.live.get(runtime_id)
        if instance is None:
            return
        kind = instance.state.actor_type
        if instance.player_view is not None:
            instance.player_view = replace(instance.player_view, riding_block=riding_block)
            if riding_block:
                instance.player_feet = None
            return
        instance.riding_block = riding_block
        if kind in _BLOCK_RIDER_CURSOR_TYPES and (body := self.actors.cursor_body_for(runtime_id)) is not None:
            self.actors.set_cursor_body(runtime_id, replace(body, riding_block=riding_block))
        if riding_block:
            if kind in ("minecraft:item", _VILLAGER):
                self.actors.set_cursor_body(runtime_id, None)
            if kind in _BLOCK_RIDER_CURSOR_TYPES or kind in ("minecraft:item", _ARMOR_STAND):
                instance.lose_footing()

    def _report_motion(self, runtime_id, axes):
        # A packet may reference an untracked actor or omit unchanged axes.
        report = EntityMovement(runtime_id, *(None if axis is None else float(axis) for axis in axes))
        self.motion_reports.publish(report, runtime_id, "movement report observer failed")

    def _move_player(self, raw):
        b = self.packets.protocol.binding
        move = self.packets.protocol.decode(raw)
        runtime_id = int(move.player_id)
        if self.motion_reports:
            self._report_motion(runtime_id, (move.pos.x, move.pos.y, move.pos.z))
        actor = self.actors.live.get(runtime_id)
        if actor is None or actor.state.actor_type != _PLAYER:
            return
        x, y, z = position = (float(move.pos.x), float(move.pos.y), float(move.pos.z))
        angles = _float_angles(move, "y_head_rot")
        state = actor.move(position, angles)
        view = actor.player_view
        unsupported = view is not None and (view.riding_block or _unsupported_view_pose(view.flags, b))
        if not (unsupported or move.riding_id or int(move.reset_position) == 3 or state.entity_id in self.actors.rides):
            # Ordinary MovePlayer retains its standing-height reference while sneaking.
            actor.player_feet = _PlayerFeet(
                (x, y - 1.62, z), self._unresolved_ride_epoch, "standing_eye_offset",
            )
        if view is not None:
            rotation = None
            ordinary_move = (move.on_ground and int(move.reset_position) == 0 and not move.riding_id
                             and actor.unique_id not in self.actors.rides and not unsupported
                             and not _unsupported_player_geometry(view.flags, state.sleeping, b))
            if ordinary_move:
                rotation = _player_rotation(move)
            actor.player_view = replace(
                view, rotation=rotation, ordinary_move=ordinary_move, riding_move=bool(move.riding_id),
            )
        self._observe_movement(state, angles, bool(move.on_ground))

    def _observe_velocity(self, raw, startup):
        motion = self.packets.protocol.decode(raw)
        runtime_id = int(motion.runtime_id)
        actor = self.actors.live.get(runtime_id)
        if actor is None:
            return
        state = actor.state
        velocity = float(motion.motion.x), float(motion.motion.y), float(motion.motion.z)
        if state.actor_type == "minecraft:item" and any(velocity):
            actor.item_grounded = False
        updates_report = self.actors.is_confirmed_remote_entity(runtime_id)
        # Opening replay records observations without seeding boat prediction.
        updates_boat = not startup and state.boat_rotation is not None
        if updates_report or updates_boat:
            if not _idle_ground_cursor_velocity(velocity):
                actor.envelope_at = None
            if self.actors.cursor_body_for(runtime_id) is not None and not _idle_ground_cursor_velocity(velocity):
                if (state.actor_type in (_CHICKEN, _ARMOR_STAND) or state.actor_type in _HOSTILE_CURSOR_TYPES
                        or (self.packets.protocol.number == 2259 and state.actor_type in _CURSOR_2259_GROUND_TYPES)):
                    actor.feet_known = False
                elif state.actor_type == _PIG:
                    actor.pig_spawn_feet_known = False
                elif state.actor_type == _VILLAGER:
                    self.actors.set_cursor_body(runtime_id, None)
            actor.update(
                reported_velocity=velocity if updates_report else state.reported_velocity,
                boat_velocity=velocity if updates_boat else state.boat_velocity,
            )

    def _move_actor(self, raw):
        b = self.packets.protocol.binding
        move = _actor_motion_data(self.packets.protocol.decode(raw))
        runtime_id = int(move.runtime_id)
        if self.motion_reports:
            axes = ((move.new_position_x, move.new_position_y, move.new_position_z)
                    if raw.packet_id == b.MoveActorDeltaPacket.ID else (move.pos.x, move.pos.y, move.pos.z))
            self._report_motion(runtime_id, axes)
        actor = self.actors.live.get(runtime_id)
        if actor is None:
            return
        state = actor.state
        protocol = self.packets.protocol.number
        protocol_2225 = protocol == 2225
        item = state.actor_type == "minecraft:item" and _supports_feature(protocol, "ordinary_survival_actions")
        spawn_only = protocol_2225 and state.actor_type == _ARMOR_STAND
        instance = actor if item or spawn_only or state.actor_type in _ACTOR_SPAWN_FEET_TYPES else None
        pending_horizontal_force = False
        absolute = raw.packet_id == b.MoveActorAbsolutePacket.ID
        if absolute:
            position = (float(move.pos.x), float(move.pos.y), float(move.pos.z))
            on_ground = bool(getattr(move, "header", 0) & 1)
            rotation_only = False
            actor.envelope_at = None
            if instance is not None:
                instance.feet_known = False
                instance.cow_view_feet_known = False
                instance.pig_spawn_feet_known = False
            if state.actor_type == "minecraft:item":
                self.actors.set_cursor_body(runtime_id, None)
        else:
            # Omitted coordinates retain values but do not prove a new feet reference.
            axes = move.new_position_x, move.new_position_y, move.new_position_z
            position = tuple(float(v) if v is not None else old for v, old in zip(axes, state.position))
            has_axes = any(v is not None for v in axes)
            finite = all(map(math.isfinite, position))
            on_ground = bool(move.is_on_ground)
            forced = move.force_move or move.force_completion or move.force_move_local_entity
            rotation_only = on_ground and not has_axes and not forced
            if actor.envelope_at is not None:
                if forced or not finite or math.dist(position, state.position) > 4.:
                    actor.envelope_at = None
                else:
                    actor.envelope_at = monotonic()
                    actor.envelope_moving = position != state.position or not on_ground
            if item and protocol == 2259 and forced:
                self.actors.set_cursor_body(runtime_id, None)
            if instance is not None and protocol_2225 and (spawn_only or state.actor_type == _CHICKEN):
                instance.feet_known = self.actors._retain_spawn_feet(
                    instance, axes, rotation_only=rotation_only, grounded_delta=on_ground and finite and not forced)
            elif instance is not None:
                # A delta with omitted axes can only keep a previously verified feet position.
                strict_feet = state.actor_type in _STRICT_CURSOR_FEET_TYPES
                complete_position = all(value is not None for value in axes)
                if protocol_2225 and state.actor_type == _PIG and not rotation_only:
                    instance.pig_spawn_feet_known = False
                hostile = protocol_2225 and state.actor_type in _HOSTILE_CURSOR_TYPES
                grounded_hostile = hostile and on_ground and finite
                body = self.actors.cursor_body_for(runtime_id)
                if hostile and (not grounded_hostile
                                or (body is not None and body.on_ground is None
                                    and not move.force_move and has_axes)):
                    instance.feet_known = False
                if strict_feet and not protocol_2225:
                    if protocol == 2259 and state.actor_type in _CURSOR_2259_GROUND_TYPES:
                        # A good spawn may continue along a proven level-ground
                        # coordinate stream. An unproved transition cannot be
                        # repaired by a later rotation-only report.
                        instance.feet_known = (instance.feet_known and on_ground
                                               and axes[1] is None and finite
                                               and (not has_axes or
                                                    (body is not None and body.on_ground is True
                                                     and axes[0] is not None and axes[2] is not None))
                                               and not forced)
                    else:
                        instance.feet_known = instance.feet_known and not has_axes
                if protocol_2225 and state.actor_type in _CURSOR_BODY_TYPES and forced:
                    # Both stock hostile actors retained the grounded feet reference across
                    # a single horizontal force, then confirmed it with an ordinary no-position delta.
                    horizontal = (hostile and instance.feet_known and body is not None and body.on_ground is True
                                  and axes[1] is None and ((axes[0] is None) != (axes[2] is None)))
                    known = (move.force_move and not move.force_completion and not move.force_move_local_entity
                             and (complete_position or horizontal) and state.entity_id not in self.actors.rides and body is not None
                             and (not hostile or grounded_hostile)
                             and _cursor_pose(body, b, standing=True))
                    pending_horizontal_force = known and horizontal
                    if strict_feet:
                        instance.feet_known = known
                    else:
                        instance.cow_view_feet_known = known
                if not strict_feet and complete_position:
                    instance.feet_known = state.entity_id not in self.actors.rides
        pitch, yaw, head_yaw = angles = tuple(
            None if angle is None else _actor_angle(angle)
            for angle in (getattr(move, "rot_x", None), getattr(move, "rot_y", None), getattr(move, "rot_y_head", None))
        )
        state = actor.move(position, angles)
        body = self.actors.cursor_body_for(runtime_id)
        if body is not None and state.actor_type == _VILLAGER:
            if not rotation_only:
                self.actors.set_cursor_body(runtime_id, None)
            elif body.on_ground is not True:
                self.actors.set_cursor_body(runtime_id, replace(body, on_ground=True))
        elif (body is not None and state.actor_type in _CURSOR_BODY_TYPES
              and (pending_horizontal_force or body.on_ground != on_ground)):
            self.actors.set_cursor_body(runtime_id, replace(body, on_ground=None if pending_horizontal_force else on_ground))
        self._observe_movement(state, angles, on_ground)

    def _on_packet(self, raw, *, startup: bool = False) -> None:
        if self.actors.closed:
            return
        packet_id = raw.packet_id
        b = self.packets.protocol.binding
        lifecycle_observers = ()
        lifecycle_events: list[EntityLifecycleEvent] | None = None
        firework = None
        if self._lifecycle:
            match packet_id:
                case (b.AddActorPacket.ID | b.AddPlayerPacket.ID | b.AddItemActorPacket.ID | b.AddPaintingPacket.ID
                      | b.RemoveActorPacket.ID | b.TakeItemActorPacket.ID | b.PlayerListPacket.ID
                      | b.ChangeDimensionPacket.ID):
                    lifecycle_observers = self._lifecycle.audience()
                    lifecycle_events = []
        if packet_id == b.DisconnectPacket.ID:
            self._end_session()
        elif packet_id == b.AnimatePacket.ID:
            self._observe_animation(raw)
        elif packet_id == b.ActorEventPacket.ID:
            self._observe_actor_event(raw)
        elif packet_id == b.UpdateAttributesPacket.ID:
            self._observe_attribute_update(raw)
        elif packet_id == b.MobEffectPacket.ID:
            self._observe_effect_update(raw)
        elif packet_id == b.packet_id("ItemRegistryPacket"):
            packet = self.packets.protocol.decode(raw)
            self._item_names = {int(item.id): str(item.name) for item in packet.items}
        elif packet_id == b.PlayerListPacket.ID:
            self._observe_roster(raw, lifecycle_events, startup)
        elif packet_id == b.UpdatePlayerGameTypePacket.ID:
            packet = self.packets.protocol.decode(raw)
            entity_id = int(packet.target_player)
            mode = packet.player_game_type
            if entity_id and entity_id != self.actors.own_entity_id:
                runtime_id = self.actors.runtime(entity_id)
                view = self.actors.player_view(runtime_id)
                if view is not None:
                    self.actors.live[runtime_id].player_view = replace(view, game_mode=mode)
                if mode in _EXPLICIT_GAME_MODES:
                    players = [player for player in self.roster.members.values() if player.entity_id == entity_id]
                    if len(players) == 1 and players[0].uuid != self.actors.own_uuid:
                        self.roster.mode(players[0], mode, startup=startup)
        elif packet_id == b.PlayerSkinPacket.ID:
            packet = self.packets.protocol.decode(raw)
            self.roster.skin(packet, startup=startup)
        elif packet_id == b.AddPlayerPacket.ID:
            self._spawn_player(raw, lifecycle_events, startup)
        elif packet_id == b.SetActorDataPacket.ID:
            self._apply_actor_metadata(raw,startup=startup)
        elif packet_id == b.MobEquipmentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            runtime_id = int(packet.runtime_id)
            current = self.actors.equipment_for(runtime_id)
            if current is None:
                # Protocol 2225 uses the zero selectors in INVENTORY for the actor's main hand.
                if (self.packets.protocol.number == 2225 and packet.container_id == b.ContainerID.INVENTORY
                        and packet.slot == packet.selected_slot == 0
                        and (instance := self.actors.nonplayer_actor(runtime_id)) is not None):
                    self._publish_actor_equipment(runtime_id, instance, startup=startup,
                                                  main_hand=_stack_snapshot(packet.item))
                return
            if packet.container_id == b.ContainerID.INVENTORY:
                self._publish_player_equipment(current, replace(
                    current, selected_slot=int(packet.selected_slot), main_hand=_stack_snapshot(packet.item),
                ))
            elif packet.container_id == b.ContainerID.OFFHAND:
                actor = self.actors.live[runtime_id]
                offhand = _stack_snapshot(packet.item)
                if offhand != actor.state.last_observed_offhand:
                    actor.update(last_observed_offhand=offhand)
        elif packet_id == b.MobArmorEquipmentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            runtime_id = int(packet.runtime_id)
            current = self.actors.equipment_for(runtime_id)
            if current is None and (instance := self.actors.nonplayer_actor(runtime_id)) is None:
                return
            armor = dict(head=_stack_snapshot(packet.head), chest=_stack_snapshot(packet.torso),
                         legs=_stack_snapshot(packet.legs), feet=_stack_snapshot(packet.feet))
            if current is not None:
                self._publish_player_equipment(current, replace(current, **armor))
            else:
                self._publish_actor_equipment(runtime_id, instance, startup=startup, **armor,
                                              body=_stack_snapshot(getattr(packet, "body", None)))
        elif packet_id == b.AddActorPacket.ID:
            firework = self._spawn_actor(raw, lifecycle_events, startup)
        elif packet_id == b.SetActorLinkPacket.ID:
            self._observe_link(self.packets.protocol.decode(raw).link)
        elif packet_id == getattr(getattr(b, "SetPassengerOfBlockPacket", None), "ID", None):
            self._observe_block_passenger(raw)
        elif packet_id == b.AddItemActorPacket.ID:
            packet = self.packets.protocol.decode(raw)
            state = self._item_state(packet)
            metadata = getattr(getattr(packet, "data", None), "data", ())
            instance = self._record(state, spawn_metadata=metadata, lifecycle_events=lifecycle_events)
            if instance is None:
                return
            if _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"):
                body = _cursor_body(metadata, b)
                if not _player_flag(body.flags, b.ActorFlags.RIDING):
                    instance.feet_known = True
                    if self.packets.protocol.number == 2259 and state.reported_velocity == (0., 0., 0.):
                        instance.item_grounded = None
                    self.actors.set_cursor_body(state.runtime_id, body)
            self._drops.publish(state, state.runtime_id, "drop observer failed")
        elif packet_id == b.AddPaintingPacket.ID:
            painting = _painting_snapshot(self.packets.protocol.decode(raw))
            self._record(EntityState(
                painting.entity_id, painting.runtime_id, _PAINTING, painting.position, painting=painting,
            ), lifecycle_events=lifecycle_events)
            if self.spawns:
                self.spawns.publish(EntitySpawn(painting.entity_id, painting.runtime_id, _PAINTING, painting.position),
                                    painting.runtime_id, "painting observer failed", kind="painting")
        elif packet_id == b.ChangeDimensionPacket.ID:
            # Actors from the previous dimension are no longer observable.
            self.actors.dimension_epoch += 1

            self._clear_links()
            for events in self.actors.streams:
                events.change_dimension()
            self._own_shield_asserted = False
            if lifecycle_events is not None:
                lifecycle_events.extend(
                    EntityLifecycleEvent("left", state, "dimension_changed") for state in self.snapshot()
                )
            self._clear_actors()
        elif packet_id == b.RespawnPacket.ID and self._own_shield_asserted:
            packet = self.packets.protocol.decode(raw)
            if (packet.runtime_id in (0, self.actors.own_runtime_id)
                    and packet.state == b.PlayerRespawnState.READY_TO_SPAWN):
                self._own_shield_asserted = False
        elif packet_id == b.RemoveActorPacket.ID:
            entity_id = int(self.packets.protocol.decode(raw).entity_id)
            self.removals.publish(entity_id, None, "removal observer failed")
            self._forget_links(entity_id)
            runtime_id = self.actors.runtime(entity_id)
            if runtime_id is not None:
                self._forget_runtime(runtime_id, lifecycle_events=lifecycle_events, reason="remove_actor")
            elif entity_id:
                self._equipment_removals.append((self._equipment_removal_cursor() + 1, entity_id))
        elif packet_id == b.MovePlayerPacket.ID:
            self._move_player(raw)
        elif packet_id == b.TakeItemActorPacket.ID:
            packet = self.packets.protocol.decode(raw)
            runtime_id, collector = int(packet.item_id), int(packet.actor_id)
            instance = self.actors.live.get(runtime_id)
            state = None if instance is None else instance.state
            if state is not None and state.actor_type != "minecraft:item":
                # A delayed Take cannot retire a different actor reusing the runtime ID.
                return
            pickup = ItemPickup(runtime_id, collector, self.actors.bound_entity_id(runtime_id),
                                self.actors.bound_entity_id(collector), state)
            if instance is not None:
                instance.item_take = pickup
            self._forget_runtime(runtime_id, lifecycle_events=lifecycle_events, reason="pickup")
            self.pickups.publish(pickup, runtime_id, "pickup observer failed")
        elif packet_id == b.SetActorMotionPacket.ID:
            self._observe_velocity(raw, startup)
        elif packet_id in (b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID):
            self._move_actor(raw)
        # Other packet observers may already have changed the subscriptions.
        if lifecycle_events and not self.actors.closed:
            for event in lifecycle_events:
                # Roster updates can project the local unique ID onto a remote runtime.
                if event.entity.runtime_id != self.actors.own_runtime_id:
                    self._lifecycle.publish(event, event.entity.runtime_id, "entity lifecycle observer failed",
                                            audience=lifecycle_observers)
        if firework is not None and not self.actors.closed:
            attached_firework, firework_observers = firework
            self.attached_firework_events.publish(
                attached_firework, attached_firework.runtime_id, "attached firework observer failed",
                audience=firework_observers)

    async def attack(self, movement, inventory, runtime_id: int, *,
                     hit_height: float = 0.5) -> None:
        """Submit an attack transaction; server damage is observed separately."""
        await self._use_actor(movement, inventory, runtime_id,
                              hit_height=hit_height, interact=False)

    async def interact(self, movement, inventory, runtime_id: int, *,
                       hit_height: float = 0.5, _before_send: Callable[[int, object], None] | None = None) -> None:
        """Submit a right-click actor transaction; no server effect is implied."""
        await self._use_actor(movement, inventory, runtime_id,
                              hit_height=hit_height, interact=True, _before_send=_before_send)

    async def interact_at(self, movement, inventory, runtime_id: int,
                          position: tuple[float, float, float]) -> None:
        b = self.packets.protocol.binding
        invalid_position = "position must contain three finite world coordinates representable by Vec3"
        if not isinstance(position, Sequence) or len(position) != 3:
            raise ValueError(invalid_position)
        try:
            hit_pos = b.Vec3(x=position[0], y=position[1], z=position[2])
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError(invalid_position) from error
        if not all(map(math.isfinite, (hit_pos.x, hit_pos.y, hit_pos.z))):
            raise ValueError(invalid_position)

        await self._use_actor(movement, inventory, runtime_id, interact=True, hit_pos=hit_pos)

    async def mount(self, movement, inventory, runtime_id: int) -> None:
        await self._use_actor(movement, inventory, runtime_id, hit_height=0.5, interact=True, mounting=True)

    async def swing(
        self, player_id: int, source: str = "NONE", *, hand: Literal["mainhand", "offhand"] = "mainhand",
    ) -> None:
        """Submit an arm-swing animation; packet submission is not server receipt."""
        await self.animate(player_id, "SWING", source=source, hand=hand)

    async def animate(
        self, player_id: int, action_name: str, data: float = 0.0, *,
        source: str | None = None, hand: Literal["mainhand", "offhand"] = "mainhand",
    ) -> None:
        self._require_live()
        b = self.packets.protocol.binding
        await self.packets.send(animation(b, player_id, action_name, data, source=source, hand=hand))

    async def _use_actor(self, movement, inventory, runtime_id: int, *,
                         hit_height: float = 0.5, interact: bool, mounting: bool = False, hit_pos=None,
                         _before_send: Callable[[int, object], None] | None = None) -> None:
        """Use an ItemUseOnActor transaction with the selected item and position."""
        self._require_live()
        instance = self.actors.actor_instance(runtime_id)
        epoch = self.actors.dimension_epoch
        if hit_pos is not None and instance is None:
            raise LookupError("entity is not currently observed")
        if mounting and (instance is None or not instance.unique_id):
            raise ValueError("vehicle actor is not currently observed")

        def require_target():
            self._require_live()
            # A spawn always replaces the instance, even for identical wire
            # IDs. A late matching roster entry only enriches that instance.
            if self.actors.dimension_epoch != epoch or self.actors.live.get(runtime_id) is not instance:
                if mounting:
                    raise RuntimeError("vehicle target changed while waiting to mount")
                raise LookupError("entity target changed while waiting to interact")
            return None if instance is None else instance.state

        await movement.wait_for_position_sync()
        actor = require_target()
        slot = inventory.selected_slot
        item = inventory.item_or_empty(slot)
        held = _stack_snapshot(item)
        # Position sync waits for a server pose. Flat walking can then advance the
        # input origin through committed frames before the server sends another pose.
        x, y, z = movement._actor_interaction_origin()
        b = self.packets.protocol.binding
        if hit_pos is None:
            # Use the player's position when the target actor is outside the tracking cache.
            target = actor.position if actor is not None else (x, y, z)
            if (actor is not None and actor.actor_type == _PLAYER and self.get(runtime_id) is actor
                    and self.packets.protocol.number == 2225):
                feet, trusted = self.actors._cursor_feet(actor, b)
                if trusted:
                    assert feet is not None
                    target = feet
            hit_pos = b.Vec3(x=target[0], y=target[1] + hit_height, z=target[2])
        # Measured Survival point budget, independent of the cursor box and pursuit distance.
        if (not mounting and self._game_mode() == b.GameType.SURVIVAL
                and math.dist((x, y, z), (hit_pos.x, hit_pos.y, hit_pos.z)) > 6.5):
            raise ValueError("entity interaction point is out of reach")
        action = b.ItemUseOnActorInventoryTransaction(
            transaction=b.InventoryTransaction(actions=[]),
            runtime_id=runtime_id,
            action_type=(b.ItemUseOnActorInventoryTransaction.ActionType.INTERACT
                         if interact else b.ItemUseOnActorInventoryTransaction.ActionType.ATTACK),
            slot=slot,
            item=item,
            from_pos=b.Vec3(x=x, y=y, z=z),
            hit_pos=hit_pos,
        )
        packet = b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            legacy_set_item_slots=None,
            variant_transaction=action,
        )

        def admit():
            current = require_target()
            if actor is not None and current.position != actor.position:
                raise LookupError("entity moved before interaction submission")
            if movement._actor_interaction_origin() != (x, y, z):
                raise RuntimeError("player moved before interaction submission")
            if slot != inventory.selected_slot or _stack_snapshot(inventory.item_or_empty(slot)) != held:
                raise RuntimeError("selected item changed before interaction submission")
            if _before_send is not None:
                _before_send(slot, item)

        await self.packets.send(packet, _before_send=admit)

    async def wait_for_spawn(self, *, actor_type: str | None = None, timeout: float = 15) -> EntitySpawn:
        """Wait for AddActor, also accepting AddPainting for a painting filter."""
        # An unfiltered AddActor wait excludes the separate painting packet.
        return await self.spawns.wait(timeout=timeout, kind=None if actor_type == _PAINTING else "actor",
                                      predicate=lambda event: actor_type is None or event.actor_type == actor_type)

    async def wait_for_item_pickup(
        self, *, item_runtime_id: int | None = None, collector_runtime_id: int | None = None,
        item_entity_id: int | None = None, collector_entity_id: int | None = None, timeout: float = 15,
    ) -> ItemPickup:
        """Observe the next matching server pickup in the current dimension."""
        self._require_live()
        # A wire ID can be reused even within one batch. Bind known actors
        # before yielding and accept a Take only from those same instances.
        item = self.actors.live.get(item_runtime_id)
        collector = self.actors.live.get(collector_runtime_id)

        def matches(take):
            if item is not None and item.item_take is not take:
                return False
            if collector is not None and self.actors.live.get(collector_runtime_id) is not collector:
                return False
            return ((item_runtime_id is None or item_runtime_id == take.item_runtime_id)
                    and (collector_runtime_id is None or collector_runtime_id == take.collector_runtime_id)
                    and (item_entity_id is None or item_entity_id == take.item_entity_id)
                    and (collector_entity_id is None or collector_entity_id == take.collector_entity_id))

        return await self.pickups.wait(timeout=timeout, predicate=matches)

    async def wait_for_item_drop(self, timeout: float = 15) -> EntityState:
        """Observe the next server-sent item spawn, not an inventory transfer."""
        return await self._drops.wait(timeout=timeout)

    async def wait_for_removal(self, entity_id: int, *, timeout: float = 15) -> None:
        """Wait for a new RemoveActor referencing the server's unique actor ID."""
        await self.removals.wait(timeout=timeout, predicate=lambda removed: removed == entity_id)

    def subscribe_entity_movement(self, callback: Callable[[EntityMovementUpdate], None]) -> Callable[[], None]:
        return self._movements.subscribe(callback)

    async def wait_for_movement(self, runtime_id: int, *, timeout: float = 15) -> EntityMovement:
        """Observe the next movement packet for a specific actor runtime ID.

        Delta packets omit unchanged axes; this is not a full position snapshot.
        """
        return await self.motion_reports.wait(timeout=timeout, predicate=lambda event: event.runtime_id == runtime_id)

    async def wait_for_movement_matching(
        self, runtime_id: int, predicate: Callable[[EntityState], bool], *,
        entity_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Match this visible actor's current snapshot, then snapshots after movement packets.

        Pass its unique ID to check the initial runtime ID binding. The wait ends
        if the actor leaves view or is replaced, the dimension changes, or the
        entity session closes. The synchronous predicate runs in packet order.
        """
        self._require_live()
        state = self.get(runtime_id)
        # A player with contradictory AddPlayer and roster identities has no view.
        if (state is None or runtime_id not in self.actors.live
                or (state.entity_id and self.actors.get_by_unique_id(state.entity_id) is not state)
                or (self.actors.player_uuid(runtime_id) is not None and self.actors.player_view(runtime_id) is None)
                or (entity_id is not None and entity_id != (state.entity_id or None))):
            raise LookupError("entity is not currently observed")

        initial = EntityMovementUpdate(state, None, None, None, False)
        event = await self._movements.wait(runtime_id, timeout=timeout,
                                          predicate=lambda update: predicate(update.entity), initial=initial)
        return event.entity

    def _observe_movement(
        self, state: EntityState, angles: tuple[float | None, float | None, float | None], on_ground: bool,
    ) -> None:
        instance = self.actors.live.get(state.runtime_id)
        if instance is not None and state.actor_type == "minecraft:item":
            instance.item_grounded = (on_ground and instance.feet_known and not instance.riding_block
                                      and state.entity_id not in self.actors.rides)
        if self._movements:
            event = EntityMovementUpdate(state, *angles, on_ground)
            self._movements.publish(event, state.runtime_id, "entity movement observer failed",
                                      broadcast=state.runtime_id != self.actors.own_runtime_id)
