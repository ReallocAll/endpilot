"""Bedrock post-NetworkSettings compression, batches and live packet dispatch."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from math import isfinite
from typing import Literal, TYPE_CHECKING
from weakref import ref
import zlib

from bedrock_protocol import DecodeError
from cramjam import DecompressionError, snappy

from .client_clock import ClientClock
from .protocol import RawPacket, read_batch, write_batch
from .qa import PacketTimeline
from .transport import MessageTransport

if TYPE_CHECKING:
    from .bot import Bot


MAX_DECOMPRESSED_BATCH_SIZE = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class TeleportAcknowledgement:
    """A local teleport acknowledgement submitted to the transport."""

    client_tick: int
    position: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class SubmittedMovementInput:
    """A decoded PlayerAuthInput frame successfully submitted to the transport.

    Rotation is the (pitch, yaw) pair in degrees when both axes are finite.
    """

    client_tick: int
    position: tuple[float, float, float]
    pos_delta: tuple[float, float, float]
    input_flags: tuple[str, ...]
    rotation: tuple[float, float] | None = None


_CallbackKind = Literal["credentials", "join", "send", "recv", "encryption", "close"]


class _SuppliedCallback:
    def __init__(self, transport: "_SuppliedTransport", kind: _CallbackKind):
        self.bot = transport.bot
        self.transport = ref(transport)
        self.kind = kind
        self.finished = asyncio.Event()
        self.parent = _supplied_callback.get()


_supplied_callback: ContextVar[_SuppliedCallback | None] = ContextVar("supplied_transport_callback", default=None)


def _current_supplied_callback(bot: "Bot") -> _SuppliedCallback | None:
    activity = _supplied_callback.get()
    while activity is not None and activity.bot() is not bot:
        activity = activity.parent
    return activity


class _SuppliedTransport:
    """Own one adopted link and the I/O already admitted on that link."""

    def __init__(self, bot: "Bot", transport: MessageTransport):
        self.bot = ref(bot)
        self.transport = transport
        self.completion: asyncio.Future[None] | None = None
        self.drain_task: asyncio.Task[None] | None = None
        self._physical_close: asyncio.Task[None] | None = None
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @contextmanager
    def callback(self, kind: _CallbackKind) -> Iterator[None]:
        activity = _SuppliedCallback(self, kind)
        token = _supplied_callback.set(activity)
        try:
            yield
        finally:
            activity.finished.set()
            _supplied_callback.reset(token)

    @property
    def closing(self) -> bool:
        return self.completion is not None or self._physical_close is not None

    def check_open(self) -> None:
        if self.closing:
            raise ConnectionError("packet stream closed")

    @contextmanager
    def _io(self, kind: _CallbackKind) -> Iterator[None]:
        self.check_open()
        self._in_flight += 1
        self._idle.clear()
        try:
            with self.callback(kind):
                yield
        finally:
            self._in_flight -= 1
            if not self._in_flight:
                self._idle.set()

    async def send(self, data: bytes) -> None:
        with self._io("send"):
            await self.transport.send(data)

    async def recv(self) -> bytes:
        with self._io("recv"):
            return await self.transport.recv()

    def enable_encryption(self, key: bytes) -> None:
        with self._io("encryption"):
            getattr(self.transport, "enable_encryption")(key)

    def start_close(self) -> asyncio.Task[None]:
        if self._physical_close is None:
            self._physical_close = asyncio.create_task(self._close_link())
        return self._physical_close

    async def _close_link(self) -> None:
        with self.callback("close"):
            await self.transport.close()

    async def wait_for_io(self) -> None:
        await self._idle.wait()


@dataclass(slots=True)
class _OriginalPlay:
    order: int = 0
    ingress: int = 0  # One mark per original transport batch, not per dequeue.
    current: RawPacket | None = None
    dispatching: bool = False  # Includes replay, which cannot be original.
    receipt: "_PlayPacketProof | None" = None


@dataclass(frozen=True, slots=True)
class _PlayPacketProof:
    packets: object
    reader: asyncio.Task
    raw: RawPacket
    order: int
    ingress: int


class _NavigationWireError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _NavigationWire:
    """One opt-in writer; the caller still owns start and terrain validation."""

    def __init__(self, packets):
        self.packets = packets
        self.task = self.reader = None
        self.request_cut = None
        self.read_count = 0
        self.terrain_current = None
        self.in_flight = self.retired = False
        self._parked = self._resumed = self._cold_registered = False
        self._opening_tail = None  # None: ordinary; True: undecided; False: resolved/terminal.
        self._unused_opening_tail = self._frontier_request = None
        self._rolling_boundary = self._rolling_supplemented = None
        self._entered_auth = self._definite_auth = None
        self.definite_auth_tick = 0
        self.next_tick = 1

    def begin(self, requests: tuple[RawPacket, ...], request_current: Callable[[], bool], *,
              optional_opening_tail: bool = False, rolling_frontier: bool = False):
        reader, task = self.packets._reader_task, asyncio.current_task()
        if (self.retired or self.reader is not None or task is None or reader is None
                or reader is task or reader.done() or reader.cancelling()):
            raise _NavigationWireError("wire_owner_unavailable", "owned navigation requires an unused original reader and writer")
        header = self.packets.protocol.binding.SubChunkRequestPacket.ID
        if (type(requests) is not tuple or not 1 <= len(requests) <= 2
                or optional_opening_tail and len(requests) != 2
                or rolling_frontier and (optional_opening_tail or len(requests) != 1)
                or any(type(raw) is not RawPacket or raw.header != header or type(raw.body) is not bytes
                       for raw in requests)
                or len({raw.body for raw in requests}) != len(requests)):
            raise ValueError("invalid exact navigation terrain requests")
        self.reader, self.task = reader, task
        self._requests, self._request_current = requests, request_current
        if rolling_frontier:
            self._rolling_boundary = 1
        if optional_opening_tail:
            self._opening_tail = True

    @property
    def active_requests(self):
        return self._requests[:1] if self._opening_tail else self._requests

    def resolve_opening_tail(self, exact: RawPacket, *, use: bool):
        """Choose the pre-bound second read before any opening input."""
        self._require_owner()
        if (self._opening_tail is not True or len(self._requests) != 2 or exact != self._requests[1]
                or self.read_count != 1 or self.next_tick != 1 or self.request_cut is not None
                or self.packets._original_play.receipt is not None or self._parked or self._resumed):
            raise _NavigationWireError("wire_request_invalid", "not the unentered original opening tail")
        if (self._request_current() is not True
                or self.terrain_current is None or self.terrain_current() is not True):
            self.retire()
            raise _NavigationWireError("wire_scope_unavailable", "the original terrain authority is unavailable")
        self._require_owner()
        if self._unapplied():
            self.retire()
            raise _NavigationWireError("play_dispatch_pending", "a PLAY packet is not yet applied")
        if not use:
            self._unused_opening_tail = exact
            self._requests = self._requests[:1]
        self._opening_tail = False

    def _require_owner(self):
        if (self.retired or self.in_flight or self.task is None
                or self.task is not asyncio.current_task() or self.task.cancelling()):
            raise _NavigationWireError("wire_owner_unavailable", "the player input and terrain writer is exclusively owned")
        if self.reader is not self.packets._reader_task or self.reader.done() or self.reader.cancelling():
            raise _NavigationWireError("play_reader_unavailable", "the original PLAY reader is unavailable")

    def admit_terrain(self, proof: _PlayPacketProof, current: Callable[[], bool]):
        """Consume the current request's proof without making past reads replaceable."""
        self._require_owner()
        play = self.packets._original_play
        cut, index = self.request_cut, self.read_count
        if (cut is None or play.receipt is not proof
                or (self.terrain_current is not None and self.terrain_current is not current)
                or proof.packets is not self.packets or proof.reader is not self.reader
                or not cut<proof.ingress<=play.ingress or proof.order>play.order
                or proof.raw.header != self.packets.protocol.binding.SubChunkPacket.ID):
            raise _NavigationWireError("wire_terrain_receipt_invalid", "navigation needs the original live terrain cut")
        if current() is not True or self._request_current() is not True:
            raise _NavigationWireError("wire_scope_unavailable", "navigation needs the original live terrain cut")
        self._require_owner()
        if play.receipt is not proof or self.request_cut != cut or self.read_count != index:
            raise _NavigationWireError("wire_terrain_receipt_consumed", "the original live terrain cut was already consumed")
        play.receipt = None
        self.request_cut = None
        self.read_count += 1
        self.terrain_current = current

    def entered(self, raw: RawPacket, owner):
        if owner is not self:
            raise _NavigationWireError("wire_owner_unavailable", "the player input and terrain writer is exclusively owned")
        self._require_owner()
        binding = self.packets.protocol.binding
        request = raw.header == binding.SubChunkRequestPacket.ID
        if not request and raw.header != binding.PlayerAuthInputPacket.ID:
            raise _NavigationWireError("wire_packet_unowned", "navigation does not own a foreign sub-client lane")
        index = self.read_count
        if request:
            if self.request_cut is not None or index >= len(self.active_requests) or raw != self._requests[index]:
                raise _NavigationWireError("wire_request_invalid", "not the next registered terrain request")
        elif index != len(self._requests):
            raise _NavigationWireError("wire_terrain_incomplete", "original terrain authority is incomplete")
        if (self._request_current() is not True
                or self.terrain_current is not None and self.terrain_current() is not True):
            self.retire()
            raise _NavigationWireError("wire_scope_unavailable", "the original terrain authority is unavailable")
        self._require_owner()
        if index != self.read_count or self.request_cut is not None:
            raise _NavigationWireError("wire_owner_changed", "navigation terrain ownership changed before link entry")
        # A queued or suspended dispatch may withdraw the earlier terrain.
        if (index or not request) and self._unapplied():
            self.retire()
            raise _NavigationWireError("play_dispatch_pending", "a PLAY packet is not yet applied")
        if self.packets._supplied is not None:
            self.packets._supplied.check_open()
        if request:
            self.request_cut = self.packets._original_play.ingress
        else:
            packet = self.packets.protocol.decode(raw)
            if packet.client_tick != self.next_tick:
                raise _NavigationWireError("wire_tick_conflict", "navigation input tick is not consecutive")
            self.next_tick += 1
            self._entered_auth = raw
        self.in_flight = True

    def _unapplied(self) -> bool:
        return bool(self.packets._pending or self.packets._replayed or self.packets._original_play.dispatching)

    def _neutral_boundary(self, terminal: RawPacket) -> bool:
        if self._definite_auth != terminal:
            return False
        q = self.packets.protocol.decode(terminal)
        return (q.client_tick == self.next_tick-1 and not q.input_data
                and not any(v.x or v.y for v in (q.move,q.analog_move_vector,q.raw_move_vector))
                and not any((q.pos_delta.x,q.pos_delta.y,q.pos_delta.z)))

    def register_rolling_cold(self, request: RawPacket, terminal: RawPacket, *, supplemental=False):
        """Bind one new read, optionally completing the current neutral's terrain cut."""
        self._require_owner()
        boundary = self._rolling_boundary
        allowed = boundary is not None and (
            boundary==self.next_tick and self._rolling_supplemented!=boundary
            if supplemental else boundary<self.next_tick
        )
        if (not allowed
                or self.request_cut is not None or self.read_count!=len(self._requests)
                or type(request) is not RawPacket
                or request.header!=self.packets.protocol.binding.SubChunkRequestPacket.ID
                or type(request.body) is not bytes or request in self._requests
                or not self._neutral_boundary(terminal)):
            raise _NavigationWireError("wire_request_invalid", "not a new owned neutral frontier")
        if self._request_current() is not True or self.terrain_current() is not True:
            raise _NavigationWireError("wire_scope_unavailable", "the original terrain authority is unavailable")
        if self._unapplied():
            raise _NavigationWireError("play_dispatch_pending", "a PLAY packet is not yet applied")
        self._rolling_boundary = self.next_tick
        if supplemental:
            self._rolling_supplemented = self.next_tick
        self._requests += (request,)

    def park(self, terminal: RawPacket, *, frontier: RawPacket | None = None) -> bool:
        """Release a task after a definite neutral submission; not a rest report."""
        self._require_owner()
        if frontier is None:
            if self._opening_tail is not None:
                return False
        elif self._opening_tail is not False or frontier != self._unused_opening_tail:
            return False
        if (self._resumed or self._rolling_boundary is not None or not self._neutral_boundary(terminal)
                or self._request_current() is not True
                or self.terrain_current is None or self.terrain_current() is not True):
            return False
        self._require_owner()
        if self._unapplied():
            return False
        self._frontier_request = frontier
        self.task, self._parked = None, True
        return True

    def resume(self):
        if not self._parked or self.retired:
            raise _NavigationWireError("wire_resume_unavailable", "no retained navigation submission")
        self._parked, self._resumed = False, True
        self.task = asyncio.current_task()
        self._require_owner()
        # Keep the existing read count, currentness guards and global tick.
        if self._unapplied():
            self.retire()
            raise _NavigationWireError("play_dispatch_pending", "the retained navigation scope is unavailable")
        if self._request_current() is not True or self.terrain_current() is not True:
            self.retire()
            raise _NavigationWireError("wire_scope_unavailable", "the retained navigation scope is unavailable")
        self._resume_tick = self.next_tick

    def register_cold(self, request: RawPacket):
        self._require_owner()
        if (not self._resumed or self._cold_registered or self.next_tick != self._resume_tick
                or self.request_cut is not None or self.read_count != len(self._requests)
                or type(request) is not RawPacket
                or request.header != self.packets.protocol.binding.SubChunkRequestPacket.ID
                or type(request.body) is not bytes or request in self._requests
                or self._frontier_request is not None and request != self._frontier_request):
            raise _NavigationWireError("wire_request_invalid", "not an unused resumed terrain request")
        if self._request_current() is not True or self.terrain_current() is not True:
            raise _NavigationWireError("wire_scope_unavailable", "not an unused resumed terrain request")
        self._require_owner()
        self._requests += (request,)
        self._cold_registered = True

    def finish(self, completed: bool):
        self.in_flight = False
        if completed and self._entered_auth is not None:
            self._definite_auth = self._entered_auth
            self.definite_auth_tick = self.next_tick - 1
        self._entered_auth = None
        if not completed:
            # A failed or cancelled send may already have entered the link.
            self.retire()

    def retire(self):
        self._parked = False
        self.retired = True


class PacketConnection:
    """Typed/raw packets over an already-negotiated message transport."""

    def __init__(self, transport, protocol, settings, *, timeline: PacketTimeline | None = None,
                 clock: ClientClock | None = None, _supplied: _SuppliedTransport | None = None):
        self.transport = transport
        self._supplied = _supplied
        self.protocol = protocol
        self.algorithm = int(settings.compression_algorithm)
        self.threshold = int(settings.compression_threshold)
        self._timeline = timeline
        self._clock = clock
        self._pending = deque()
        self._pending_tick: int | None = None
        self._replayed = deque()
        self._subscribers = []
        self._sent_subscribers = []
        self._teleport_ack_subscribers: dict[object, Callable[[TeleportAcknowledgement], None]] = {}
        self._movement_input_subscribers: dict[object, Callable[[SubmittedMovementInput], None]] = {}
        self._reader_end_subscribers = []
        self._waiters = deque()
        self._reader_task = None
        self._read_start: asyncio.Event | None = None
        self._original_play: _OriginalPlay | None = None
        self._navigation_wire: _NavigationWire | None = None
        self._pre_play_navigation_traffic = False
        if self.algorithm not in (0, 1, 65535):
            raise NotImplementedError(f"compression algorithm {self.algorithm} is not supported")

    @property
    def _link(self):
        return self.transport if self._supplied is None else self._supplied

    async def send(self, packet, *, _before_send=None, _navigation_wire=None) -> None:
        if self._supplied is not None:
            self._supplied.check_open()
        reader = self._reader_task
        if reader is not None and reader.done():
            if reader.cancelled():
                raise ConnectionError("packet stream closed")
            reader.result()
            raise ConnectionError("packet reader stopped")
        raw = packet if isinstance(packet, RawPacket) else self.protocol.encode(packet)
        guard = self._navigation_wire
        protected = raw.packet_id in (144, 175)
        if guard is not None and protected:
            raw = RawPacket(int(raw.header), bytes(raw.body))
        data = write_batch([raw])
        if self.algorithm != 65535:
            if self.threshold > 0 and len(data) >= self.threshold:
                if self.algorithm == 0:
                    compressed = zlib.compress(data, level=7, wbits=-15)
                else:
                    compressed = snappy.compress_raw(data)
                data = bytes([self.algorithm]) + compressed if len(compressed) < len(data) else b"\xff" + data
            else:
                data = b"\xff" + data
        # An unauthorized caller must not run a link-entry callback.
        if guard is not None and protected:
            if _navigation_wire is not guard:
                raise _NavigationWireError("wire_owner_unavailable", "the player input and terrain writer is exclusively owned")
            guard._require_owner()
        elif _navigation_wire is not None:
            raise _NavigationWireError("wire_packet_unowned", "no navigation authority for this packet")
        if _before_send is not None:
            _before_send()
        if protected and self._navigation_wire is not guard:
            raise _NavigationWireError("wire_owner_changed", "navigation ownership changed before transport entry")
        if guard is not None and protected:
            guard.entered(raw, _navigation_wire)
            completed = False
            try:
                await self._link.send(data)
                completed = True
            except (RuntimeError, ConnectionError, TimeoutError, ValueError) as error:
                raise _NavigationWireError("transport_write_uncertain", "owned lower-link write did not complete") from error
            finally:
                guard.finish(completed)
        else:
            if protected and self._reader_task is None:
                self._pre_play_navigation_traffic = True
            await self._link.send(data)
        if self._timeline is not None and not isinstance(packet, RawPacket):
            self._timeline._record_sent(type(packet).__name__)
        acknowledgements = tuple(self._teleport_ack_subscribers.values()) if self._teleport_ack_subscribers else ()
        movement_inputs = tuple(self._movement_input_subscribers.values()) if self._movement_input_subscribers else ()
        self._notify(self._sent_subscribers, raw.packet_id)
        if acknowledgements or movement_inputs:
            self._notify_input_submission(raw, acknowledgements, movement_inputs)

    def _notify_input_submission(
        self, raw: RawPacket,
        acknowledgements: tuple[Callable[[TeleportAcknowledgement], None], ...],
        movement_inputs: tuple[Callable[[SubmittedMovementInput], None], ...],
    ) -> None:
        input_type = self.protocol.binding.PlayerAuthInputPacket
        if raw.packet_id != input_type.ID:
            return
        try:
            packet = self.protocol.decode(raw)
        except DecodeError:
            # Raw sends can submit an undecodable body. The transport still accepted it.
            return
        flags = packet.input_data
        handled_teleport = bool(acknowledgements) and input_type.InputData.HANDLED_TELEPORT in flags
        if not (movement_inputs or handled_teleport):
            return
        tick = int(packet.client_tick)
        pos = packet.pos
        position = pos.x, pos.y, pos.z
        if handled_teleport:
            self._notify(acknowledgements, TeleportAcknowledgement(tick, position))
        if movement_inputs:
            delta = packet.pos_delta
            rot = packet.rot
            pitch, yaw = rot.x, rot.y
            rotation = (pitch, yaw) if isfinite(pitch) and isfinite(yaw) else None
            event = SubmittedMovementInput(
                tick, position, (delta.x, delta.y, delta.z), tuple(flag.name for flag in flags),
                rotation=rotation,
            )
            self._notify(movement_inputs, event)

    async def _read_wire(self, *, _end_on_close: bool = False) -> RawPacket | None:
        if self._replayed:
            return self._replayed.popleft()
        while not self._pending:
            # The last receive can request local close and still return a valid batch.
            if _end_on_close and self._supplied is not None and self._supplied.closing:
                return None
            data = await self._link.recv()
            if self._timeline is not None and self._clock is not None:
                # Login can suspend between packets from this same wire batch.
                self._pending_tick = self._clock.tick
            if self.algorithm != 65535:
                if not data:
                    raise ConnectionError("empty compressed batch")
                algorithm, data = data[0], data[1:]
                if algorithm not in (self.algorithm, 255):
                    raise ValueError(f"unexpected compression header {algorithm}")
                if algorithm == 0:
                    decoder = zlib.decompressobj(wbits=-15)
                    try:
                        data = decoder.decompress(data, MAX_DECOMPRESSED_BATCH_SIZE + 1)
                    except zlib.error as error:
                        raise ValueError("invalid compressed batch") from error
                    if (
                        len(data) > MAX_DECOMPRESSED_BATCH_SIZE
                        or not decoder.eof
                        or decoder.unused_data
                        or decoder.unconsumed_tail
                    ):
                        raise ValueError("invalid compressed batch")
                elif algorithm == 1:
                    try:
                        if snappy.decompress_raw_len(data) > MAX_DECOMPRESSED_BATCH_SIZE:
                            raise ValueError("invalid compressed batch")
                        data = snappy.decompress_raw(data)
                    except DecompressionError as error:
                        raise ValueError("invalid compressed batch") from error
            self._pending.extend(read_batch(data))
            if _end_on_close and self._original_play is not None and self._pending:
                self._original_play.ingress += 1
        raw = self._pending.popleft()
        if self._timeline is not None:
            self._timeline._record(self.protocol, raw, tick=self._pending_tick)
        if _end_on_close and self._original_play is not None:
            # This branch dequeued from the wire batch, not _replayed.
            self._original_play.order += 1
            self._original_play.current = raw
        return raw

    def _claim_navigation_wire(self) -> _NavigationWire:
        """Attach the private one-action writer before PLAY starts."""
        if (self.protocol.number != 2225 or self._reader_task is not None
                or self._navigation_wire is not None or self._pre_play_navigation_traffic):
            raise RuntimeError("owned navigation requires unused stock PLAY transport")
        if self._original_play is None:
            self._track_original_play()
        self._navigation_wire = _NavigationWire(self)
        return self._navigation_wire

    def _track_original_play(self) -> None:
        """Opt in before PLAY; normal raw subscribers still see replay."""
        if self._reader_task is not None or self._original_play is not None:
            raise RuntimeError("original PLAY tracking must start before the reader")
        self._original_play = _OriginalPlay()

    def _original_play_cut(self) -> int:
        if self._original_play is None:
            raise RuntimeError("original PLAY tracking is disabled")
        return self._original_play.order

    def _original_play_order(self, raw: RawPacket) -> int | None:
        play = self._original_play
        if (play is not None and play.current is raw and self._reader_task is not None
                and asyncio.current_task() is self._reader_task):
            return play.order
        return None

    def _original_play_proof(self, raw: RawPacket) -> _PlayPacketProof | None:
        order = self._original_play_order(raw)
        if order is None or raw.header != self.protocol.binding.SubChunkPacket.ID:
            return None
        play = self._original_play
        if play.receipt is None or play.receipt.raw is not raw:
            play.receipt = _PlayPacketProof(self,self._reader_task,raw,order,play.ingress)
        return play.receipt

    def subscribe_raw(self, callback):
        """Observe incoming packets after join without consuming another reader's stream."""
        return self._subscribe(self._subscribers, callback)

    def subscribe_sent(self, callback):
        """Pass the packet ID to a synchronous observer after a successful transport send."""
        return self._subscribe(self._sent_subscribers, callback)

    def _subscribe_teleport_acknowledgements(self, callback: Callable[[TeleportAcknowledgement], None]) -> Callable[[], None]:
        return self._subscribe_input_submission(self._teleport_ack_subscribers, callback)

    def _subscribe_movement_inputs(self, callback: Callable[[SubmittedMovementInput], None]) -> Callable[[], None]:
        return self._subscribe_input_submission(self._movement_input_subscribers, callback)

    @staticmethod
    def _subscribe_input_submission[Event](
        subscribers: dict[object, Callable[[Event], None]], callback: Callable[[Event], None],
    ) -> Callable[[], None]:
        token = object()
        subscribers[token] = callback

        def unsubscribe() -> None:
            subscribers.pop(token, None)

        return unsubscribe

    def _end_input_observation(self) -> None:
        self._teleport_ack_subscribers.clear()
        self._movement_input_subscribers.clear()

    @staticmethod
    def _subscribe(subscribers, callback):
        subscribers.append(callback)

        def unsubscribe():
            if callback in subscribers:
                subscribers.remove(callback)

        return unsubscribe

    @staticmethod
    def _notify(subscribers, value):
        for callback in tuple(subscribers):
            try:
                callback(value)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "packet observer failed",
                    "exception": error,
                    "callback": callback,
                })

    def _replay_before_receiving(self, packets):
        """Deliver already observed login packets before new play traffic."""
        self._replayed.extendleft(reversed(packets))

    async def wait_for_packet(self, packet_id: int | tuple[int, ...], *, timeout: float | None = 15, match=None) -> RawPacket:
        """Wait for one of the specified packet IDs; distinguish loss from timeout."""
        packet_ids = (packet_id,) if isinstance(packet_id, int) else packet_id
        reader = self._reader_task
        if reader is None:
            raise RuntimeError("packet receiver has not started")
        received = asyncio.get_running_loop().create_future()

        def observe(raw):
            if raw.packet_id not in packet_ids or received.done():
                return
            try:
                if match is None or match(raw):
                    received.set_result(raw)
            except (Exception, asyncio.CancelledError) as error:
                received.set_exception(error)

        unsubscribe = self.subscribe_raw(observe)
        try:
            async with asyncio.timeout(timeout):
                done, _ = await asyncio.wait((received, reader), return_when=asyncio.FIRST_COMPLETED)
            if received in done:
                return received.result()
            if reader.cancelled():
                raise ConnectionError("packet stream closed while waiting")
            failure = reader.exception()
            if failure is not None:
                raise ConnectionError("packet stream lost while waiting") from failure
            raise ConnectionError("packet reader stopped while waiting")
        finally:
            unsubscribe()
            # Cancellation can win after the matcher has already failed.
            if received.done() and not received.cancelled():
                received.exception()

    def start_receiving(self, *, _before_dispatch=None):
        """Start or return the one reader that serves all packet observers."""
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._dispatch(_before_dispatch))
            self._reader_task.add_done_callback(self._notify_reader_end)
        return self._reader_task

    def _defer_receiving_until(self, ready: asyncio.Event) -> None:
        """Hold the initial live read until the join publishes its state."""
        self._read_start = ready

    def subscribe_reader_end(self, callback):
        """Observe the live reader ending without starting a second read."""
        return self._subscribe(self._reader_end_subscribers, callback)

    def _reader_end_result(self) -> tuple[bool, BaseException | None]:
        """Read the reader's completion and cause even before its callbacks run."""
        reader = self._reader_task
        if reader is None or not reader.done():
            return False, None
        return True, None if reader.cancelled() else reader.exception()

    def _publish_reader_end(self, cause: BaseException | None) -> None:
        subscribers = tuple(self._reader_end_subscribers)
        self._reader_end_subscribers.clear()
        for callback in subscribers:
            try:
                callback(cause)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "reader end observer failed",
                    "exception": error,
                    "callback": callback,
                })

    def _fail_raw_reads(self, error):
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_exception(error)

    def _notify_reader_end(self, reader):
        cause = None if reader.cancelled() else reader.exception()
        # Dispatch reports receive errors inline. This callback still covers cancellation,
        # including cancellation before the coroutine starts.
        if not isinstance(cause, Exception):
            self._publish_reader_end(cause)
            self._fail_raw_reads(ConnectionError("connection closed"))

    async def _dispatch(self, before_dispatch):
        try:
            if self._read_start is not None:
                await self._read_start.wait()
                self._read_start = None
            while True:
                raw = await self._read_wire(_end_on_close=True)
                if raw is None:
                    return
                if self._original_play is not None:
                    self._original_play.dispatching = True
                try:
                    if before_dispatch is not None:
                        await before_dispatch(raw)
                    self._notify(self._subscribers, raw)
                    while self._waiters:
                        waiter = self._waiters.popleft()
                        if not waiter.done():
                            waiter.set_result(raw)
                            break
                finally:
                    if self._original_play is not None:
                        self._original_play.current = None
                        self._original_play.dispatching = False
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Invalidate observations before releasing readers or completing the reader task.
            self._publish_reader_end(error)
            self._fail_raw_reads(error)
            raise

    async def recv_raw(self) -> RawPacket:
        reader = self._reader_task
        if reader is None:
            raw = await self._read_wire()
            assert raw is not None
            return raw
        if reader.done():
            if reader.cancelled():
                raise ConnectionError("connection closed")
            reader.result()
            raise ConnectionError("packet reader stopped")
        # Once dispatch runs, a direct read waits for the *next* live packet.
        # Subscribe before receiving to observe every packet of a particular type.
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            return await waiter
        except asyncio.CancelledError:
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass  # Dispatch or close already removed it.
            raise

    async def recv(self):
        return self.protocol.decode(await self.recv_raw())

    def _cancel_reader(self) -> None:
        reader = self._reader_task
        if reader is not None and not reader.cancelling():
            reader.cancel()

    async def _close_reader(self) -> None:
        if self._navigation_wire is not None:
            self._navigation_wire.retire()
        try:
            if self._reader_task is not None:
                if self._supplied is None:
                    self._reader_task.cancel()
                else:
                    self._cancel_reader()
                try:
                    await self._reader_task
                except asyncio.CancelledError:
                    pass
        finally:
            self._fail_raw_reads(ConnectionError("connection closed"))

    async def close(self) -> None:
        physical = None if self._supplied is None else self._supplied.start_close()
        try:
            await self._close_reader()
        finally:
            if physical is None:
                await self.transport.close()
            else:
                await asyncio.shield(physical)
