"""Passive observations of sound, particles and block feedback."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, Protocol

from bedrock_protocol import DecodeError, ProtocolVersion, nbt

from .block_data import _hashes_for_name
from .blocks import Blocks
from .compression import PacketConnection
from .containers import _ENDER_CHEST, _SHULKER_BOXES

if TYPE_CHECKING:
    from .login import _SessionEndState


SoundKind = Literal["play", "stop", "level", "level_event", "update"]
_Position = tuple[float, float, float]
_Cell = tuple[int, int, int]
_CRACK_EVENTS = {3600: "crack_start", 3601: "crack_end", 3602: "crack_progress"}
# Names follow minecraft-data bedrock/1.26.60 packet_level_event. IDs are classified
# by corroborated protocol definitions. This table covers ordinary effect IDs.
_LEVEL_EVENT_SOUNDS_2225 = MappingProxyType({
    1000: "sound_click",
    1001: "sound_click_fail",
    1002: "sound_shoot",
    1003: "sound_door",
    1004: "sound_fizz",
    1005: "sound_ignite",
    1007: "sound_ghast",
    1008: "sound_ghast_shoot",
    1009: "sound_blaze_shoot",
    1010: "sound_door_bump",
    1012: "sound_door_crash",
    1018: "sound_enderman_teleport",
    1020: "sound_anvil_break",
    1021: "sound_anvil_use",
    1022: "sound_anvil_fall",
    1030: "sound_pop",
    1032: "sound_portal",
    1040: "sound_itemframe_add_item",
    1041: "sound_itemframe_remove",
    1042: "sound_itemframe_place",
    1043: "sound_itemframe_remove_item",
    1044: "sound_itemframe_rotate_item",
    1050: "sound_camera",
    1051: "sound_orb",
    1052: "sound_totem",
    1060: "sound_armor_stand_break",
    1061: "sound_armor_stand_hit",
    1062: "sound_armor_stand_fall",
    1063: "sound_armor_stand_place",
    1064: "pointed_dripstone_land",
    1065: "dye_used",
    1066: "ink_sack_used",
    1067: "sound_amethyst_resonate",
})
_LEVEL_EVENT_PARTICLES_2225 = MappingProxyType({
    2000: "particle_shoot",
    2001: "particle_destroy",
    2002: "particle_splash",
    2003: "particle_eye_despawn",
    2004: "particle_spawn",
    2005: "particle_crop_growth",
    2006: "particle_guardian_curse",
    2007: "particle_death_smoke",
    2008: "particle_block_force_field",
    2009: "particle_projectile_hit",
    2010: "particle_dragon_egg_teleport",
    2011: "particle_crop_eaten",
    2012: "particle_critical",
    2013: "particle_enderman_teleport",
    2014: "particle_punch_block",
    2015: "particle_bubble",
    2016: "particle_evaporate",
    2017: "particle_destroy_armor_stand",
    2018: "particle_breaking_egg",
    2019: "particle_destroy_egg",
    2020: "particle_evaporate_water",
    2021: "particle_destroy_block_no_sound",
    2022: "particle_knockback_roar",
    2023: "particle_teleport_trail",
    2024: "particle_point_cloud",
    2025: "particle_explosion",
    2026: "particle_block_explosion",
    2027: "particle_vibration_signal",
    2028: "particle_dripstone_drip",
    2029: "particle_fizz_effect",
    2030: "particle_wax_on",
    2031: "particle_wax_off",
    2032: "particle_scrape",
    2033: "particle_electric_spark",
    2034: "particle_turtle_egg",
    2035: "particle_sculk_shriek",
    2036: "sculk_catalyst_bloom",
    2040: "dust_plume",
    3603: "particle_punch_block_down",
    3604: "particle_punch_block_up",
    3605: "particle_punch_block_north",
    3606: "particle_punch_block_south",
    3607: "particle_punch_block_west",
    3608: "particle_punch_block_east",
    3609: "particle_shoot_white_smoke",
    3610: "particle_breeze_wind_explosion",
    3611: "particle_trial_spawner_detection",
    3612: "particle_trial_spawner_spawning",
    3613: "particle_trial_spawner_ejecting",
    3614: "particle_wind_explosion",
    9815: "add_particle_smash_attack_ground_dust",
    9816: "add_particle_creaking_heart_trail",
    # Legacy LevelEvent IDs are 0x4000 | ParticleType. Use the unique named types
    # from EndstoneMC/bedrock-data@40570f0, omitting NONE and the ambiguous type 90.
    0x4001: "bubble",
    0x4002: "bubblemanual",
    0x4003: "crit",
    0x4004: "blockforcefield",
    0x4005: "smoke",
    0x4006: "explode",
    0x4007: "evaporation",
    0x4008: "flame",
    0x4009: "candleflame",
    0x400A: "lava",
    0x400B: "largesmoke",
    0x400C: "reddust",
    0x400D: "risingborderdust",
    0x400E: "iconcrack",
    0x400F: "snowballpoof",
    0x4010: "largeexplode",
    0x4011: "hugeexplosion",
    0x4012: "breezewindexplosion",
    0x4013: "mobflame",
    0x4014: "heart",
    0x4015: "terrain",
    0x4016: "townaura",
    0x4017: "portal",
    0x4019: "watersplash",
    0x401A: "watersplashmanual",
    0x401B: "waterwake",
    0x401C: "dripwater",
    0x401D: "driplava",
    0x401E: "driphoney",
    0x401F: "stalactitedripwater",
    0x4020: "stalactitedriplava",
    0x4021: "fallingdust",
    0x4022: "mobspell",
    0x4023: "mobspellambient",
    0x4024: "mobspellinstantaneous",
    0x4025: "ink",
    0x4026: "slime",
    0x4027: "rainsplash",
    0x4028: "villagerangry",
    0x4029: "villagerhappy",
    0x402A: "enchantingtable",
    0x402B: "trackingemitter",
    0x402C: "note",
    0x402D: "witchspell",
    0x402E: "carrotboost",
    0x402F: "mobappearance",
    0x4030: "endrod",
    0x4031: "dragonbreath",
    0x4032: "spit",
    0x4033: "totem",
    0x4034: "food",
    0x4035: "fireworksstarter",
    0x4036: "fireworks",
    0x4037: "fireworksoverlay",
    0x4038: "balloongas",
    0x4039: "coloredflame",
    0x403A: "sparkler",
    0x403B: "conduit",
    0x403C: "bubblecolumnup",
    0x403D: "bubblecolumndown",
    0x403E: "sneeze",
    0x403F: "shulkerbullet",
    0x4040: "bleach",
    0x4041: "dragondestroyblock",
    0x4042: "myceliumdust",
    0x4043: "fallingborderdust",
    0x4044: "campfiresmoke",
    0x4045: "campfiresmoketall",
    0x4046: "dragonbreathfire",
    0x4047: "dragonbreathtrail",
    0x4048: "blueflame",
    0x4049: "soul",
    0x404A: "obsidiantear",
    0x404B: "portalreverse",
    0x404C: "snowflake",
    0x4051: "wax",
    0x4052: "electricspark",
    0x4053: "shriek",
    0x4054: "sculksoul",
    0x4055: "sonicexplosion",
    0x4058: "dustplume",
    0x4059: "whitesmoke",
    0x405C: "wolfarmorcrack",
    0x405E: "creakingcrumble",
    0x405F: "paleoakleaves",
    0x4060: "eyeblossomopen",
    0x4061: "eyeblossomclose",
    0x4062: "greenflame",
    0x4063: "pausemobgrowth",
    0x4064: "resetmobgrowth",
    0x4065: "sulfurcube",
    0x4066: "orangepoplarleaves",
    0x4067: "redpoplarleaves",
    0x4068: "yellowpoplarleaves",
    0x4069: "iceballbreak",
})
# Known LevelEvent particle IDs with conflicting names in the fixed 2225 sources.
_UNNAMED_LEVEL_EVENT_PARTICLES_2225 = frozenset((3615, 3616, 16474))
_BLOCK_PARTICLE_EVENTS_2225 = frozenset((2001, 3603, 3604, 3605, 3606, 3607, 3608))
_PISTON_STATES = {0: "piston_retracted", 1: "piston_extending", 2: "piston_extended", 3: "piston_retracting"}
_PAIRABLE_CHESTS = frozenset((
    "minecraft:chest", "minecraft:trapped_chest",
    "minecraft:copper_chest", "minecraft:exposed_copper_chest",
    "minecraft:weathered_copper_chest", "minecraft:oxidized_copper_chest",
    "minecraft:waxed_copper_chest", "minecraft:waxed_exposed_copper_chest",
    "minecraft:waxed_weathered_copper_chest", "minecraft:waxed_oxidized_copper_chest",
))
_LID_BLOCKS = _SHULKER_BOXES.union(_PAIRABLE_CHESTS, (_ENDER_CHEST,))
_CHEST_ROOT_TAGS = {"id": nbt.StringTag, "x": nbt.IntTag, "y": nbt.IntTag, "z": nbt.IntTag,
                    "pairx": nbt.IntTag, "pairz": nbt.IntTag, "pairlead": nbt.ByteTag}
_NOTE_INSTRUMENTS = MappingProxyType({
    0: "note.harp",
    1: "note.bd",
    2: "note.snare",
    3: "note.hat",
    4: "note.bassattack",
    5: "note.flute",
    6: "note.bell",
    7: "note.guitar",
    8: "note.chime",
    9: "note.xylophone",
    10: "note.iron_xylophone",
    11: "note.cow_bell",
    12: "note.didgeridoo",
    13: "note.bit",
    14: "note.banjo",
    15: "note.pling",
    16: "note.trumpet",
    17: "note.trumpet_exposed",
    18: "note.trumpet_weathered",
    19: "note.trumpet_oxidized",
    20: "note.zombie",
    21: "note.skeleton",
    22: "note.creeper",
    23: "note.enderdragon",
    24: "note.witherskeleton",
    25: "note.piglin",
})


# Six head sounds moved up by four slots between BDS 1.26.3 and 1.26.14.
_BASE_INSTRUMENTS = MappingProxyType({i: _NOTE_INSTRUMENTS[i] for i in range(16)})
_HEAD_INSTRUMENTS = MappingProxyType({
    **_BASE_INSTRUMENTS, **{i - 4: _NOTE_INSTRUMENTS[i] for i in range(20, 26)},
})
_RELEASES = frozenset(v.protocol for v in ProtocolVersion.SUPPORTED_VERSIONS)


def vanilla_note_instruments(protocol: int = 2225) -> Mapping[int, str]:
    """Return the read-only vanilla catalog of Bedrock sound identifiers by instrument ID."""
    if type(protocol) is not int or protocol not in _RELEASES:
        raise ValueError(f"unsupported vanilla note instrument protocol {protocol!r}")
    if protocol < 589:
        return _BASE_INSTRUMENTS
    return _HEAD_INSTRUMENTS if protocol < 944 else _NOTE_INSTRUMENTS


def _xyz(pos):
    return (pos.x, pos.y, pos.z)


def _chest_pair(root, position: _Cell) -> tuple[_Cell, int] | None:
    if root is None or any(key not in root or type(root[key]) is not tag for key, tag in _CHEST_ROOT_TAGS.items()):
        return None
    if root["id"].value != "Chest" or tuple(root[axis].value for axis in "xyz") != position:
        return None
    lead = root["pairlead"].value
    if lead not in (0, 1):
        return None
    return (root["pairx"].value, position[1], root["pairz"].value), lead


def _piston_attached_blocks(root) -> tuple[_Cell, ...] | None:
    attached = root["AttachedBlocks"] if "AttachedBlocks" in root else None
    if type(attached) is not nbt.ListTag or len(attached) % 3:
        return None
    coordinates = tuple(attached)
    if any(type(coordinate) is not nbt.IntTag for coordinate in coordinates):
        return None
    return tuple((coordinates[i].value, coordinates[i + 1].value, coordinates[i + 2].value)
                 for i in range(0, len(coordinates), 3))


@dataclass(frozen=True, slots=True)
class SoundEvent:
    """One incoming sound packet, with its decoded fields in ``packet``."""

    kind: SoundKind
    dimension_id: int
    packet: object
    name: str | None = None
    position: _Position | None = None

    @property
    def volume(self) -> float | None:
        return getattr(getattr(self.packet, "event", self.packet), "volume", None)

    @property
    def pitch(self) -> float | None:
        return getattr(getattr(self.packet, "event", self.packet), "pitch", None)

    @property
    def event_id(self) -> int | None:
        return getattr(self.packet, "event_id", None)

    @property
    def data(self) -> int | None:
        return getattr(self.packet, "data", None)


@dataclass(frozen=True, slots=True)
class VibrationPath:
    """The target and timing values of a received vibration path packet."""

    target_type: str
    target_position: _Position | None
    speed: float
    time_to_live: float


@dataclass(frozen=True, slots=True)
class BlockExplosionParticles:
    """The radius and ordered positions reported for an explosion particle effect."""

    radius: float
    positions: tuple[_Position, ...]


@dataclass(frozen=True, slots=True)
class ParticleEvent:
    """A particle spawn or classified level event with its decoded packet."""

    dimension_id: int
    name: str | None
    position: _Position
    packet: object
    vibration: VibrationPath | None = None
    block_explosion: BlockExplosionParticles | None = None

    @property
    def event_id(self) -> int | None:
        return getattr(self.packet, "event_id", None)

    @property
    def data(self) -> int | None:
        data = getattr(self.packet, "data", None)
        return data if type(data) is int else None


def _finite_nbt_float(tag) -> float | None:
    if isinstance(tag, nbt.FloatTag) and isfinite(tag.value):
        return tag.value
    return None


def _vibration_position(tag) -> tuple[str | None, _Position | None]:
    if not isinstance(tag, nbt.CompoundTag):
        return None, None
    fields = dict(tag.items())
    kind = fields.get("type")
    if not isinstance(kind, nbt.StringTag) or not kind.value:
        return None, None
    if kind.value != "vec3":
        return kind.value, None
    x, y, z = (_finite_nbt_float(fields.get(axis)) for axis in "xyz")
    return kind.value, None if x is None or y is None or z is None else (x, y, z)


def _vibration_particle(packet, dimension: int, name: str) -> ParticleEvent | None:
    fields = dict(packet.data.items())
    _, origin = _vibration_position(fields.get("origin"))
    target_type, target = _vibration_position(fields.get("target"))
    speed = _finite_nbt_float(fields.get("speed"))
    time_to_live = _finite_nbt_float(fields.get("timeToLive"))
    if (origin is None or target_type is None or (target_type == "vec3" and target is None)
            or speed is None or time_to_live is None):
        return None
    return ParticleEvent(dimension, name, origin, packet, VibrationPath(target_type, target, speed, time_to_live))


def _block_explosion_particle(packet, dimension: int, name: str) -> ParticleEvent | None:
    fields = dict(packet.data.items())
    x, y, z = (_finite_nbt_float(fields.get(f"origin{axis}")) for axis in "XYZ")
    radius = _finite_nbt_float(fields.get("radius"))
    size = fields.get("size")
    # Each reported position needs three fields beyond the origin, radius and size.
    if (x is None or y is None or z is None or radius is None or not isinstance(size, nbt.IntTag)
            or not 0 <= size.value <= (len(fields) - 5) // 3):
        return None
    positions = []
    for index in range(size.value):
        px, py, pz = (_finite_nbt_float(fields.get(f"pos{index}{axis}")) for axis in "xyz")
        if px is None or py is None or pz is None:
            return None
        positions.append((px, py, pz))
    return ParticleEvent(dimension, name, (x, y, z), packet,
                         block_explosion=BlockExplosionParticles(radius, tuple(positions)))


@dataclass(frozen=True, slots=True)
class BlockEvent:
    """Block feedback from one packet, with a kind derived when established.

    ``note_tuning`` is the block's tuning index on explicit note tuning events.
    """

    kind: str
    dimension_id: int
    position: _Position | None
    packet: object
    chest_partner: _Cell | None = None
    piston_face: int | None = None
    piston_attached_blocks: tuple[_Cell, ...] | None = None
    note_tuning: int | None = None
    _note_protocol: int = 2225

    @property
    def server_sound_handle(self) -> int | None:
        """Return the handle reported by an explicit record-start event."""
        return getattr(self.packet, "server_sound_handle", None) if self.kind == "record_started" else None

    def _note_data(self) -> int | None:
        if self.kind != "note":
            return None
        data = getattr(self.packet, "data", None)
        return data if type(data) is int and data >= 0 else None

    @property
    def note_pitch(self) -> int | None:
        """Return the note sound's low-byte pitch parameter.

        For mob heads, the sound pitch can differ from the block's tuning.
        """
        data = self._note_data()
        return None if data is None else data & 0xFF

    @property
    def instrument_id(self) -> int | None:
        """Return the numeric Bedrock instrument from a note event."""
        if self.kind == "note_tuning":
            return getattr(self.packet, "b0", None)
        data = self._note_data()
        return None if data is None else data >> 8

    @property
    def instrument_sound(self) -> str | None:
        """Return the vanilla Bedrock sound identifier for a known note instrument."""
        instrument_id = self.instrument_id
        return None if instrument_id is None else vanilla_note_instruments(self._note_protocol).get(instrument_id)


class WorldFeedbackHandler(Protocol):
    """Sound, particle, and block feedback observations for one Client connection."""

    async def wait_for_sound(self, name: str | None, kind: SoundKind | None, timeout: float) -> SoundEvent: ...
    def subscribe_sound(
        self, callback: Callable[[SoundEvent], None], *, name: str | None, kind: SoundKind | None,
    ) -> Callable[[], None]: ...
    async def wait_for_particle(self, name: str | None, timeout: float, *, include_unnamed: bool) -> ParticleEvent: ...
    def subscribe_particle(
        self, callback: Callable[[ParticleEvent], None], *, name: str | None, include_unnamed: bool,
    ) -> Callable[[], None]: ...
    async def wait_for_block_event(self, position: _Position | None, kind: str | None, timeout: float) -> BlockEvent: ...
    def subscribe_block_events(
        self, callback: Callable[[BlockEvent], None], *, position: _Position | None, kind: str | None,
    ) -> Callable[[], None]: ...
    def close(self) -> None: ...


type WorldFeedbackFactory = Callable[[PacketConnection, WorldFeedback], WorldFeedbackHandler]


def _level_sound_name(packet) -> str | None:
    # Through 975 the wire carries an enum. Only map the verified note event.
    event_id = getattr(packet, "event_id", None)
    if event_id is not None:
        return "note" if getattr(event_id, "name", None) == "NOTE" else None
    return packet.sound_event if isinstance(packet.sound_event, str) else None


class WorldFeedback:
    def __init__(self, packets: PacketConnection, blocks: Blocks, end_state: "_SessionEndState"):
        self.packets = packets
        self.blocks = blocks
        self.binding = packets.protocol.binding
        self._is_2225 = packets.protocol.number == 2225
        b = self.binding
        self._level_sound_id = b.packet_id("LevelSoundEventPacket") or b.packet_id("LevelSoundEventPacketV1")
        self._sound_ids = (b.PlaySoundPacket.ID, b.StopSoundPacket.ID, self._level_sound_id)
        update = getattr(b, "ClientboundUpdateSoundDataPacket", None)
        if update is not None:
            self._sound_ids += (update.ID,)
        self._particle_ids = (b.packet_id("SpawnParticleEffectPacket"),)
        self._block_ids = (b.BlockEventPacket.ID, self._level_sound_id,
                           b.BlockActorDataPacket.ID, b.LevelEventPacket.ID)
        if self._is_2225:
            self._sound_ids += (b.LevelEventPacket.ID,)
            self._particle_ids += (b.LevelEventPacket.ID, b.packet_id("LevelEventGenericPacket"))
        self._end_state = end_state
        self._closed = False
        self._subscriptions: dict[object, Callable[[], None]] = {}
        self._unsubscribe_reader_end: Callable[[], None] | None = None

    def close(self, _cause: BaseException | None = None) -> None:
        self._close_subscriptions()

    def _close_subscriptions(self, _cause: BaseException | None = None) -> None:
        self._closed = True
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
            self._unsubscribe_reader_end = None
        for unsubscribe in self._subscriptions.values():
            unsubscribe()
        self._subscriptions.clear()

    def _event(self, raw, project, filters):
        # Capture the dimension during this dispatch, before the next packet can change it.
        try:
            packet = self.packets.protocol.decode(raw)
        except DecodeError:
            if self._is_2225 and raw.packet_id == self.binding.packet_id("LevelEventGenericPacket"):
                return None
            raise
        event = project(packet, self.blocks.dimension_id)
        if event is not None and all(value is None or getattr(event, field) == value for field, value in filters.items()):
            return event
        return None

    async def _wait(self, packet_ids, project, timeout, **filters):
        observed = None

        def observe(raw):
            nonlocal observed
            observed = self._event(raw, project, filters)
            return observed is not None

        await self.packets.wait_for_packet(packet_ids, match=observe, timeout=timeout)
        return observed

    def _subscribe(self, packet_ids, project, callback, **filters) -> Callable[[], None]:
        if self._closed or self._end_state.result is not None or self.packets._reader_end_result()[0]:
            raise ConnectionError("world feedback subscription stream is closed")
        registrations = self._subscriptions
        key = object()

        def observe(raw):
            # A previous observer can unsubscribe this one during the current dispatch.
            if key not in registrations:
                return
            if raw.packet_id == self.binding.DisconnectPacket.ID:
                self._close_subscriptions()
                return
            if raw.packet_id not in packet_ids:
                return
            event = self._event(raw, project, filters)
            if event is None:
                return
            try:
                callback(event)
            except asyncio.CancelledError as error:
                # A callback can raise cancellation without the shared reader being cancelled.
                asyncio.get_running_loop().call_exception_handler({
                    "message": "packet observer failed", "exception": error, "callback": callback,
                })

        def unsubscribe():
            remove_observer = registrations.pop(key, None)
            if remove_observer is not None:
                remove_observer()

        registrations[key] = self.packets.subscribe_raw(observe)
        if self._unsubscribe_reader_end is None:
            self._unsubscribe_reader_end = self.packets.subscribe_reader_end(self._close_subscriptions)
        return unsubscribe

    def _sound(self, packet, dimension: int) -> SoundEvent | None:
        b = self.binding
        if packet.ID == b.PlaySoundPacket.ID:
            # Fixed sources use eighths of a block. Attached sources can move.
            position = None
            if getattr(packet, "attach_options", None) is None:
                position = tuple(axis / 8 for axis in _xyz(packet.pos))
            return SoundEvent("play", dimension, packet, packet.name, position)
        if packet.ID == b.StopSoundPacket.ID:
            return SoundEvent("stop", dimension, packet, packet.name)
        if packet.ID == self._level_sound_id:
            name = _level_sound_name(packet)
            return SoundEvent("level", dimension, packet, name, _xyz(packet.pos))
        if self._is_2225 and packet.ID == b.LevelEventPacket.ID:
            name = _LEVEL_EVENT_SOUNDS_2225.get(packet.event_id)
            return None if name is None else SoundEvent("level_event", dimension, packet, name, _xyz(packet.pos))
        return SoundEvent("update", dimension, packet)

    async def wait_for_sound(self, name: str | None, kind: SoundKind | None, timeout: float) -> SoundEvent:
        return await self._wait(self._sound_ids, self._sound, timeout, name=name, kind=kind)

    def subscribe_sound(
        self, callback: Callable[[SoundEvent], None], *, name: str | None = None, kind: SoundKind | None = None,
    ) -> Callable[[], None]:
        return self._subscribe(self._sound_ids, self._sound, callback, name=name, kind=kind)

    def _particle(self, packet, dimension: int, *, include_unnamed: bool) -> ParticleEvent | None:
        b = self.binding
        if packet.ID == b.packet_id("SpawnParticleEffectPacket"):
            return ParticleEvent(dimension, packet.effect_name, _xyz(packet.pos), packet)
        name = _LEVEL_EVENT_PARTICLES_2225.get(packet.event_id)
        if name is None and not (include_unnamed and packet.ID == b.LevelEventPacket.ID
                                 and packet.event_id in _UNNAMED_LEVEL_EVENT_PARTICLES_2225):
            return None
        if packet.ID == b.packet_id("LevelEventGenericPacket"):
            if packet.event_id == 2026:
                return _block_explosion_particle(packet, dimension, name)
            if packet.event_id == 2027:
                return _vibration_particle(packet, dimension, name)
            return None
        return ParticleEvent(dimension, name, _xyz(packet.pos), packet)

    async def wait_for_particle(self, name: str | None, timeout: float, *, include_unnamed: bool = False) -> ParticleEvent:
        project = partial(self._particle, include_unnamed=include_unnamed)
        return await self._wait(self._particle_ids, project, timeout, name=name)

    def subscribe_particle(
        self, callback: Callable[[ParticleEvent], None], *, name: str | None = None, include_unnamed: bool = False,
    ) -> Callable[[], None]:
        project = partial(self._particle, include_unnamed=include_unnamed)
        return self._subscribe(self._particle_ids, project, callback, name=name)

    def _block_state(self, position: _Cell):
        block = self.blocks.observed_block(position)
        return None if block is None else self.blocks._vanilla_state(block.runtime_id)

    def _block_actor_id(self, position: _Cell) -> str | None:
        # Older sessions may report an actor without a usable block palette.
        root = self.blocks.observed_block_entity(position)
        if root is None or "id" not in root or not isinstance(root["id"], nbt.StringTag):
            return None
        for axis, expected in zip("xyz", position):
            if axis not in root or not isinstance(root[axis], nbt.IntTag) or root[axis].value != expected:
                return None
        return root["id"].value

    def _chest_partner(self, position: _Cell, chest_name: str) -> _Cell | None:
        first = _chest_pair(self.blocks.observed_block_entity(position), position)
        if first is None:
            return None
        partner, lead = first
        if abs(partner[0] - position[0]) + abs(partner[2] - position[2]) != 1:
            return None
        state = self._block_state(partner)
        if state is None or state.name != chest_name:
            return None
        return partner if _chest_pair(self.blocks.observed_block_entity(partner), partner) == (position, 1 - lead) else None

    def _block(self, packet, dimension: int) -> BlockEvent | None:
        b = self.binding
        position = _xyz(packet.pos)
        chest_partner = None
        piston_face = None
        piston_attached_blocks = None
        if packet.ID == b.BlockEventPacket.ID:
            kind = "block"
            if packet.b0 == 1 and packet.b1 in (0, 1):
                state = self._block_state(position)
                lid = state is not None and state.name in _LID_BLOCKS
                if state is None:
                    lid = self._block_actor_id(position) in ("Chest", "EnderChest", "ShulkerBox")
                if lid:
                    kind = "chest_open" if packet.b1 == 1 else "chest_close"
                    if state is not None and state.name in _PAIRABLE_CHESTS:
                        chest_partner = self._chest_partner(position, state.name)
        elif packet.ID == b.BlockActorDataPacket.ID:
            tag = packet.data
            actor_id = tag["id"] if "id" in tag else None
            if not isinstance(actor_id, nbt.StringTag) or actor_id.value != "PistonArm":
                return None
            piston_attached_blocks = _piston_attached_blocks(tag)
            state = tag["State"] if "State" in tag else None
            kind = _PISTON_STATES.get(state.value, "piston") if isinstance(state, nbt.ByteTag) else "piston"
            if kind != "piston":
                block_state = self._block_state(position)
                if block_state is not None:
                    piston_face = block_state.piston_face
        elif packet.ID == b.LevelEventPacket.ID:
            kind = _CRACK_EVENTS.get(packet.event_id)
            if kind is None:
                return None
            if kind == "crack_end" and position == (0, 0, 0):
                # Vanilla sent an all-zero stop position after breaking a non-origin block.
                position = None
        elif packet.ID == self._level_sound_id and _level_sound_name(packet) == "note":
            return BlockEvent("note", dimension, position, packet, _note_protocol=self.packets.protocol.number)
        else:
            return None
        return BlockEvent(kind, dimension, position, packet, chest_partner, piston_face, piston_attached_blocks)

    def _block_particle(self, packet, dimension: int) -> BlockEvent | None:
        if packet.event_id == 2001 or (self._is_2225 and packet.event_id in _BLOCK_PARTICLE_EVENTS_2225):
            return BlockEvent("block_particle", dimension, _xyz(packet.pos), packet)
        return None

    def _note_tuning(self, packet, dimension: int) -> BlockEvent | None:
        if not 0 <= packet.b1 <= 24:
            return None
        position = _xyz(packet.pos)
        state = self._block_state(position)
        if state is not None:
            if state.name != "minecraft:noteblock":
                return None
        elif (actor := self._block_actor_id(position)) is not None:
            if actor != "Music":
                return None
        else:
            # A stateless note block has the same hash on older hashed
            # servers (630 and 766) without a full SDK palette.
            block = self.blocks.observed_block(position)
            if (block is None or not self.blocks.hashed_runtime_ids or self.blocks._custom_blocks
                    or block.runtime_id not in _hashes_for_name("minecraft:noteblock")):
                return None
        return BlockEvent("note_tuning", dimension, position, packet, note_tuning=packet.b1,
                          _note_protocol=self.packets.protocol.number)

    @staticmethod
    def _record_started(packet, dimension: int) -> BlockEvent:
        return BlockEvent("record_started", dimension, _xyz(packet.block_pos), packet)

    def _block_event_source(self, kind: str | None):
        if kind == "block_particle":
            return (self.binding.LevelEventPacket.ID,), self._block_particle
        if kind == "note_tuning":
            return (self.binding.BlockEventPacket.ID,), self._note_tuning
        if kind == "record_started":
            record_id = self.binding.packet_id("RecordStartedPacket")
            return (() if record_id is None else (record_id,)), self._record_started
        return self._block_ids, self._block

    async def wait_for_block_event(self, position: _Position | None, kind: str | None, timeout: float) -> BlockEvent:
        packet_ids, project = self._block_event_source(kind)
        if not packet_ids:
            raise NotImplementedError(f"no packet for block event {kind!r} on this protocol")
        return await self._wait(packet_ids, project, timeout, position=position, kind=kind)

    def subscribe_block_events(
        self, callback: Callable[[BlockEvent], None], *, position: _Position | None = None, kind: str | None = None,
    ) -> Callable[[], None]:
        packet_ids, project = self._block_event_source(kind)
        return self._subscribe(packet_ids, project, callback, position=position, kind=kind)
