"""The local player's server-directed dimension change and loading exchange."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass


_END_DIMENSION = 2


@dataclass(frozen=True, slots=True)
class DimensionTransition:
    dimension_id: int
    position: tuple[float, float, float]
    respawn: bool
    loading_screen_id: int | None


class _DimensionTransitions:
    def __init__(self, packets):
        self._packets = packets
        self._binding = binding = packets.protocol.binding
        self.packet_ids = (binding.ChangeDimensionPacket.ID, binding.PlayerActionPacket.ID,
                           binding.DisconnectPacket.ID)
        self._credits_packet_id = binding.ShowCreditsPacket.ID if packets.protocol.number == 2225 else None
        if self._credits_packet_id is not None:
            self.packet_ids += (self._credits_packet_id,)
        self._finished_end_credits = False
        self.active: DimensionTransition | None = None
        self._closed = False
        self._waiters: set[asyncio.Future[DimensionTransition]] = set()
        self._observers: list[Callable[[DimensionTransition], None]] = []

    async def receive(self, raw, player_id, *, dimension_id, online):
        if self._closed:
            return
        b = self._binding
        if raw.packet_id == b.DisconnectPacket.ID:
            self.close()
        elif raw.packet_id == b.ChangeDimensionPacket.ID:
            packet = self._packets.protocol.decode(raw)
            pos = packet.pos
            transition = DimensionTransition(
                int(packet.dimension_id), (float(pos.x), float(pos.y), float(pos.z)),
                bool(packet.respawn), packet.loading_screen_id,
            )
            if transition.dimension_id == _END_DIMENSION and dimension_id != _END_DIMENSION:
                self._finished_end_credits = False
            self.active = transition
            await self._send_screen(b.ServerboundLoadingScreenPacketType.START_LOADING_SCREEN, transition)
        elif (raw.packet_id == self._credits_packet_id and online and dimension_id == _END_DIMENSION
              and self.active is None and not self._finished_end_credits):
            packet = self._packets.protocol.decode(raw)
            if packet.player_id == player_id and packet.credits_state == b.ShowCreditsPacket.CreditsState.START:
                self._finished_end_credits = True
                await self._packets.send(b.ShowCreditsPacket(
                    player_id=player_id, credits_state=b.ShowCreditsPacket.CreditsState.FINISHED,
                ))
        elif self.active is not None and raw.packet_id == b.PlayerActionPacket.ID:
            packet = self._packets.protocol.decode(raw)
            if packet.runtime_id != player_id or packet.action != b.PlayerActionType.CHANGE_DIMENSION_ACK:
                return
            # The ready action has no screen ID. It closes the current screen in wire order.
            transition = self.active
            await self._send_screen(b.ServerboundLoadingScreenPacketType.END_LOADING_SCREEN, transition)
            if self._closed:
                return
            await self._packets.send(b.PlayerActionPacket(
                runtime_id=player_id, action=b.PlayerActionType.CHANGE_DIMENSION_ACK,
                pos=b.BlockPos(), result_pos=b.BlockPos(), face=0,
            ))
            self.active = None
            for waiter in self._waiters:
                if not waiter.done():
                    waiter.set_result(transition)
            self._packets._notify(self._observers, transition)

    async def _send_screen(self, phase, transition):
        if transition.loading_screen_id is None:
            return
        await self._packets.send(self._binding.ServerboundLoadingScreenPacket(
            serverbound_loading_screen_packet_type=phase, loading_screen_id=transition.loading_screen_id,
        ))

    async def wait(self, timeout):
        if self._closed:
            raise ConnectionError("dimension transition stream is closed")
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await waiter
        finally:
            self._waiters.discard(waiter)

    def subscribe(self, callback: Callable[[DimensionTransition], None], *,
                  session_ended: Callable[[], bool]) -> Callable[[], None]:
        if self._closed:
            raise ConnectionError("dimension transition stream is closed")

        def observe(transition: DimensionTransition) -> None:
            # Local close publishes the end before waiting for the packet reader to stop.
            if not session_ended():
                callback(transition)

        return self._packets._subscribe(self._observers, observe)

    def close(self, cause=None):
        self._closed = True
        self.active = None
        self._observers.clear()
        for waiter in self._waiters:
            if waiter.done():
                if cause is not None and not waiter.cancelled():
                    error = waiter.exception()
                    if error is not None:
                        # A movement/session close can run before the reader
                        # callback supplies the terminal cause.
                        error.__cause__ = cause
                continue
            error = ConnectionError("dimension transition stream is closed")
            error.__cause__ = cause
            waiter.set_exception(error)
