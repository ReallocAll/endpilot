"""Original join observations for the first bounded navigation action."""

from dataclasses import dataclass
from math import isclose, isfinite
from uuid import UUID

from bedrock_protocol import DecodeError

from .protocol import RawPacket


@dataclass(frozen=True, slots=True)
class OriginalOpening:
    packets: object
    player_uuid: UUID
    runtime_id: int
    unique_id: int
    ready: tuple[float, float, float]
    look: tuple[float, float]
    ready_order: int
    initialized_order: int


class OpeningCapture:
    """Consume originals during JOIN, never raw startup replay or inferred feet."""

    def __init__(self, packets):
        if packets.protocol.number!=2225:
            raise ValueError("unsupported original opening protocol")
        self.packets=packets
        self.controls=GroundControlCapture(packets.protocol)
        self.order=0
        self.runtime_id=None
        self.player_uuid=None
        self.unique_id=None
        self.look=None
        self.ready=None
        self.ready_order=0
        self.spawn_order=0
        self.initialized_order=0
        self.invalid=False
        self._early_motion=set()

    def start_game(self, game, player_uuid, *, verified_stock: bool):
        if self.runtime_id is not None or not verified_stock or player_uuid is None:
            self.invalid=True
            return
        self.runtime_id=int(game.runtime_id)
        self.unique_id=int(game.entity_id)
        self.player_uuid=player_uuid
        self.look=game.rot.x,game.rot.y
        if (self.runtime_id<=0 or not self.unique_id or int(game.settings.spawn_settings.dimension)!=0
                or not game.block_network_ids_are_hashes or not all(map(isfinite,self.look))
                or self.runtime_id in self._early_motion or 0 in self._early_motion):
            self.invalid=True

    def original(self, raw: RawPacket):
        self.order+=1
        if self.invalid or self.initialized_order:
            return
        p=self.packets.protocol
        b=p.binding
        if self.runtime_id is not None:
            self.controls.observe(raw, self.runtime_id, self.unique_id)
        changed=(b.ChangeDimensionPacket.ID,b.CorrectPlayerMovePredictionPacket.ID,
                 b.packet_id("ServerPlayerPostMovePositionPacket"),b.DeathInfoPacket.ID)
        if raw.packet_id in changed:
            self.invalid=True
            return
        if raw.packet_id==b.PlayStatusPacket.ID:
            try:
                status=p.decode(raw)
                if int(status.status)==3:
                    if (self.spawn_order or not self.ready_order or raw.header!=b.PlayStatusPacket.ID
                            or p.encode(status)!=raw):
                        self.invalid=True
                    else:
                        self.spawn_order=self.order
            except (DecodeError,ValueError,TypeError):
                self.invalid=True
            return
        if self.spawn_order:
            self.invalid=True
            return
        own_life_packets = (b.SetPlayerGameTypePacket.ID, b.UpdatePlayerGameTypePacket.ID,
                            b.SetHealthPacket.ID, b.RemoveActorPacket.ID, b.SetActorLinkPacket.ID)
        if raw.packet_id not in (b.RespawnPacket.ID, b.MovePlayerPacket.ID,
                                 b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID,
                                 b.SetActorMotionPacket.ID, *own_life_packets):
            return
        try:
            packet=p.decode(raw)
        except (DecodeError,ValueError,TypeError):
            self.invalid=True
            return
        if raw.packet_id in own_life_packets:
            if raw.header != raw.packet_id or p.encode(packet) != raw:
                self.invalid = True
            elif type(packet) is b.SetPlayerGameTypePacket:
                self.invalid = packet.player_game_type.name != "SURVIVAL"
            elif type(packet) is b.SetHealthPacket:
                self.invalid = packet.health <= 0
            elif type(packet) is b.UpdatePlayerGameTypePacket:
                self.invalid = (self.unique_id is None or packet.target_player == self.unique_id) and (
                    packet.player_game_type.name != "SURVIVAL")
            elif type(packet) is b.RemoveActorPacket:
                self.invalid = self.unique_id is None or packet.entity_id == self.unique_id
            elif type(packet) is b.SetActorLinkPacket:
                self.invalid = self.unique_id is None or self.unique_id in (packet.link.a, packet.link.b)
            return
        if type(packet) is b.RespawnPacket:
            if self.runtime_id is not None and int(packet.runtime_id) not in (0,self.runtime_id):
                return
            if packet.state == b.PlayerRespawnState.READY_TO_SPAWN:
                if (self.runtime_id is None or self.ready is not None
                        or raw.header!=b.RespawnPacket.ID or p.encode(packet)!=raw):
                    self.invalid=True
                    return
                pos=packet.pos
                self.ready=pos.x,pos.y,pos.z
                self.ready_order=self.order
                if not all(map(isfinite,self.ready)):
                    self.invalid=True
            elif packet.state != b.PlayerRespawnState.SEARCHING_FOR_SPAWN or self.ready is not None:
                self.invalid=True
            return
        if type(packet) is b.MovePlayerPacket:
            target=int(packet.player_id)
        elif type(packet) in (b.MoveActorAbsolutePacket,b.MoveActorDeltaPacket):
            target=int(packet.move_data.runtime_id)
        else:
            if not any((packet.motion.x,packet.motion.y,packet.motion.z)):
                return
            target=int(packet.runtime_id)
        if self.runtime_id is None:
            self._early_motion.add(target)
            self.invalid=len(self._early_motion)>32
        elif target in (0, self.runtime_id):
            self.invalid = True

    def initialized(self):
        """Record the successful existing local initialization send."""
        if self.initialized_order or not 0<self.ready_order<self.spawn_order==self.order:
            self.invalid=True
            return
        self.initialized_order=self.order

    def finish(self) -> OriginalOpening | None:
        if (self.invalid or not self.initialized_order or self.ready is None
                or self.look is None or self.player_uuid is None):
            return None
        return OriginalOpening(self.packets,self.player_uuid,self.runtime_id,self.unique_id,
                               self.ready,self.look,self.ready_order,self.initialized_order)

class GroundControlCapture:
    """One original life, with no re-arm after a departure from stock controls."""

    _REQUIRED = frozenset(("speed", "abilities", 0, 26, 92, 130))
    _ATTR = ("min_value", "max_value", "current_value",
             "default_min_value", "default_max_value", "default_value")
    _FLAGS = (
        ("RIDING", "SNEAKING", "SPRINTING", "SITTING", "WALLCLIMBING",
         "SWIMMING", "GLIDING", "USINGITEM"),
        ("LAYING_DOWN", "SLEEPING", "CRAWLING", "IN_SCAFFOLDING", "DESCEND_THROUGH_BLOCK"),
    )

    def __init__(self, protocol):
        self.protocol = protocol
        self.seen = set()
        self.invalid = False

    def current(self) -> bool:
        return not self.invalid and self._REQUIRED <= self.seen

    def observe(self, raw, runtime_id: int, unique_id: int):
        b = self.protocol.binding
        if self.invalid or raw.packet_id not in (
                b.UpdateAttributesPacket.ID, b.UpdateAbilitiesPacket.ID, b.SetActorDataPacket.ID,
                b.MobEffectPacket.ID, b.MovementEffectPacket.ID):
            return
        try:
            q = self.protocol.decode(raw)
            if type(q) is b.UpdateAbilitiesPacket:
                owned = int(q.data.target_player) == unique_id
            else:
                owned = int(q.id if type(q) is b.SetActorDataPacket else q.runtime_id) == runtime_id
            if not owned:
                return
            if raw.header != raw.packet_id or self.protocol.encode(q) != raw:
                raise ValueError("noncanonical own control update")
            if type(q) is b.UpdateAttributesPacket:
                movement = [a for a in q.attribute_data if a.name == "minecraft:movement"]
                if movement:
                    values = {tuple(getattr(a, k) for k in self._ATTR) for a in movement}
                    if len(values) != 1 or any(a.modifiers for a in movement):
                        raise ValueError("ambiguous or modified movement attribute")
                    lo, hi, speed, dlo, dhi, default = values.pop()
                    if (not all(map(isfinite, (lo, hi, speed, dlo, dhi, default)))
                            or not lo <= speed <= hi or not dlo <= default <= dhi
                            or not all(isclose(v, .1, rel_tol=0, abs_tol=1e-6) for v in (speed, default))):
                        raise ValueError("nonstock movement attribute")
                    self.seen.add("speed")
            elif type(q) is b.UpdateAbilitiesPacket:
                bits, enabled, walk = 0, 0, None
                idx = b.AbilitiesIndex
                layers = sorted(q.data.layers, key=lambda l: int(l.serialized_layer))
                if len({int(l.serialized_layer) for l in layers}) != len(layers):
                    raise ValueError("ambiguous ability layers")
                for layer in layers:
                    mask = int(layer.abilities_set)
                    bits |= mask
                    enabled = enabled & ~mask | int(layer.ability_values) & mask
                    if mask & (1 << int(idx.WALK_SPEED)):
                        walk = layer.walk_speed
                restricted = (1 << int(idx.FLYING)) | (1 << int(idx.NO_CLIP))
                if enabled & restricted or walk is not None and not isclose(walk, .1, rel_tol=0, abs_tol=1e-6):
                    raise ValueError("nonstock abilities")
                if bits & restricted == restricted and walk is not None:
                    self.seen.add("abilities")
                elif "abilities" in self.seen:
                    raise ValueError("known stock abilities were withdrawn")
            elif type(q) is b.SetActorDataPacket:
                fields = set()
                for item in q.packed_items.data:
                    key, value = int(item.id), item.payload
                    if key not in (0, 26, 53, 54, 92, 130):
                        continue
                    if key in fields or not self._ordinary_field(b, key, value):
                        raise ValueError("nonordinary actor posture")
                    fields.add(key)
                self.seen.update(fields)
            elif (type(q) is b.MobEffectPacket and q.event_id.name != "REMOVE"
                  or type(q) is b.MovementEffectPacket and q.effect_duration != 0):
                raise ValueError("own movement-affecting effect")
        except (DecodeError, TypeError, ValueError):
            self.invalid = True

    def _ordinary_field(self, b, key, value):
        if key in (0, 92) and isinstance(value, b.DataItemInt64Payload):
            flags = b.ActorFlags
            mask = lambda names: sum(1 << (int(getattr(flags, name)) % 64) for name in names)
            required = mask(("HAS_COLLISION", "HAS_GRAVITY")) if key == 0 else 0
            return value.value & required == required and not value.value & mask(self._FLAGS[key == 92])
        if key == 26 and isinstance(value, b.DataItemBytePayload):
            return not value.value & 2
        close = lambda actual, nominal: isclose(actual, nominal, rel_tol=0, abs_tol=.001)
        if key in (53, 54) and isinstance(value, b.DataItemFloatPayload):
            return close(value.value, .6 if key == 53 else 1.8)
        return (key == 130 and isinstance(value, b.DataItemVec3Payload)
                and close(value.value.x, .6) and close(value.value.y, 1.8))
