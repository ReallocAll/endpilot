"""Original join observations for the first bounded navigation action."""

from dataclasses import dataclass
from math import isfinite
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
                or self.runtime_id in self._early_motion):
            self.invalid=True

    def original(self, raw: RawPacket):
        self.order+=1
        if self.invalid or self.initialized_order:
            return
        p=self.packets.protocol
        b=p.binding
        changed=(b.ChangeDimensionPacket.ID,b.CorrectPlayerMovePredictionPacket.ID,
                 b.ServerPlayerPostMovePositionPacket.ID,b.DeathInfoPacket.ID)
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
        if raw.packet_id not in (b.RespawnPacket.ID,b.MovePlayerPacket.ID,
                                  b.MoveActorAbsolutePacket.ID,b.MoveActorDeltaPacket.ID,b.SetActorMotionPacket.ID):
            return
        try:
            packet=p.decode(raw)
        except (DecodeError,ValueError,TypeError):
            self.invalid=True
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
        elif target==self.runtime_id:
            self.invalid=True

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
