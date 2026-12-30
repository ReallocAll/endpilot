"""Bedrock compression, batches and live packet dispatch."""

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
    from .client import Client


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


def _current_supplied_callback(bot: "Client") -> _SuppliedCallback | None:
    activity = _supplied_callback.get()
    while activity is not None and activity.bot() is not bot:
        activity = activity.parent
    return activity


class _SuppliedTransport:
    """Own one adopted link and the I/O already admitted on that link."""

    def __init__(self, bot: "Client", transport: MessageTransport):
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


class PacketConnection:
    """Typed/raw packets over an already-negotiated message transport."""

    def __init__(self, transport, protocol, settings, *, timeline: PacketTimeline | None = None,
                 clock: ClientClock | None = None, _supplied: _SuppliedTransport | None = None):
        self.transport = transport
        self._supplied = _supplied
        self.protocol = protocol
        self.algorithm = 0 if settings is None else int(settings.compression_algorithm)
        self.threshold = 0 if settings is None else int(settings.compression_threshold)
        # Before 1.20.60 the negotiated compressor covers every batch and
        # there is no per-batch compression selector.
        self._batch_compression_header = protocol.number >= 649
        self._timeline = timeline
        self._clock = clock
        self._pending = deque()
        self._pending_tick: int | None = None
        self._ingress_epoch = 0
        self._read_epoch: int | None = None
        self._dispatching = False
        self._original_dispatch: tuple[RawPacket, int] | None = None
        self._owned_navigation_guard = None
        self._owned_navigation_link_failed = None
        self._navigation_reader_idle: asyncio.Event | None = None
        self._replayed = deque()
        self._subscribers = []
        self._sent_subscribers = []
        self._teleport_ack_subscribers: dict[object, Callable[[TeleportAcknowledgement], None]] = {}
        self._movement_input_subscribers: dict[object, Callable[[SubmittedMovementInput], None]] = {}
        self._reader_end_subscribers = []
        self._waiters = deque()
        self._reader_task = None
        self._managed_player_input = False
        self._input_owner = None
        self._read_start: asyncio.Event | None = None
        if self.algorithm not in (0, 1, 65535):
            raise NotImplementedError(f"compression algorithm {self.algorithm} is not supported")

    @property
    def _link(self):
        return self.transport if self._supplied is None else self._supplied

    def _claim_player_input(self) -> object:
        """Reserve Client input once, before the play reader. Revocation is terminal."""
        if self._managed_player_input or self._reader_task is not None:
            raise RuntimeError("player input owner must be installed once before the play reader")
        self._managed_player_input = True
        self._input_owner = object()
        return self._input_owner

    def _install_owned_navigation_guard(self, owner, guard, *, on_link_failure=None) -> None:
        if (owner is None or owner is not self._input_owner or self._reader_task is not None
                or self._owned_navigation_guard is not None):
            raise RuntimeError("navigation guard needs the sole input owner before PLAY")
        self._owned_navigation_guard = guard
        self._owned_navigation_link_failed = on_link_failure
        self._navigation_reader_idle = asyncio.Event()

    def _original_ingress(self, raw: RawPacket) -> int | None:
        # Only synchronous dispatch of this exact object by the original
        # reader constitutes receipt, not a copied packet or startup replay.
        active = self._original_dispatch
        if active is not None and active[0] is raw and asyncio.current_task() is self._reader_task:
            return active[1]
        return None

    def _navigation_boundary_clear(self) -> bool:
        reader = self._reader_task
        return (reader is not None and not reader.done() and self._read_start is None
                and not self._pending and not self._replayed and not self._dispatching)

    async def _wait_navigation_reader_idle(self) -> None:
        if self._navigation_reader_idle is None:
            raise RuntimeError("navigation guard has not been installed")
        await self._navigation_reader_idle.wait()

    def _revoke_player_input(self, owner) -> None:
        if owner is self._input_owner:
            self._input_owner = None

    def _owns_player_input(self, packet, raw, owner) -> bool:
        cls = self.protocol.binding.PlayerAuthInputPacket
        return (owner is not None and owner is self._input_owner
                and type(packet) is cls and raw.header == cls.ID)

    async def send(self, packet, *, _before_send=None, _input_owner=None, _at_link=None) -> None:
        if self._supplied is not None:
            self._supplied.check_open()
        reader = self._reader_task
        if reader is not None and reader.done():
            if reader.cancelled():
                raise ConnectionError("packet stream closed")
            reader.result()
            raise ConnectionError("packet reader stopped")
        if isinstance(packet, RawPacket):
            raw = RawPacket(int(packet.header), bytes(packet.body)) if self._managed_player_input else packet
        else:
            raw = self.protocol.encode(packet)
        movement = self._managed_player_input and raw.packet_id == self.protocol.binding.PlayerAuthInputPacket.ID
        if movement and not self._owns_player_input(packet, raw, _input_owner):
            raise PermissionError("player input is reserved for the current driver")
        navigation_guard = self._owned_navigation_guard
        if navigation_guard is not None:
            # Reject known competing actions before a submission callback can
            # mark them as possibly sent. The selected guard ignores other traffic.
            navigation_guard(packet, raw, _input_owner, entering=False)
        data = write_batch([raw])
        data = self._compress_batch(data)
        if _before_send is not None:
            _before_send()
        if movement and not self._owns_player_input(packet, raw, _input_owner):
            raise PermissionError("input owner revoked before link handoff")
        if navigation_guard is not None:
            navigation_guard(packet, raw, _input_owner, entering=True)
        if _at_link is not None:
            # Protocol-specific guards have accepted the encoded frame. Only
            # now may the writer burn a tick that could reach the server.
            _at_link()
        try:
            await self._link.send(data)
        except BaseException:
            if self._owned_navigation_link_failed is not None:
                self._owned_navigation_link_failed(raw.packet_id)
            raise
        if self._timeline is not None and not isinstance(packet, RawPacket):
            self._timeline._record_sent(type(packet).__name__)
        acknowledgements = tuple(self._teleport_ack_subscribers.values()) if self._teleport_ack_subscribers else ()
        movement_inputs = tuple(self._movement_input_subscribers.values()) if self._movement_input_subscribers else ()
        self._notify(self._sent_subscribers, raw.packet_id)
        if acknowledgements or movement_inputs:
            self._notify_input_submission(raw, acknowledgements, movement_inputs)

    def _compress_batch(self, data: bytes) -> bytes:
        if self.algorithm == 65535:
            return data
        if self._batch_compression_header and (self.threshold <= 0 or len(data) < self.threshold):
            return b"\xff" + data
        if self.algorithm == 0:
            compressed = zlib.compress(data, level=7, wbits=-15)
        else:
            compressed = snappy.compress_raw(data)
        if not self._batch_compression_header:
            return compressed
        if len(compressed) < len(data):
            return bytes([self.algorithm]) + compressed
        return b"\xff" + data

    def _decompress_batch(self, data: bytes) -> bytes:
        algorithm = self.algorithm
        if algorithm == 65535:
            return data
        if not data:
            raise ConnectionError("empty compressed batch")
        if self._batch_compression_header:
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
        return data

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
            self._read_epoch = None
            if self._navigation_reader_idle is not None:
                self._navigation_reader_idle.clear()
            return self._replayed.popleft()
        while not self._pending:
            # The last receive can request local close and still return a valid batch.
            if _end_on_close and self._supplied is not None and self._supplied.closing:
                return None
            idle = self._navigation_reader_idle
            if idle is not None:
                idle.set()
            data = await self._link.recv()
            if idle is not None:
                idle.clear()
            self._ingress_epoch += 1
            if self._timeline is not None and self._clock is not None:
                # Login can suspend between packets from this same wire batch.
                self._pending_tick = self._clock.tick
            self._pending.extend(read_batch(self._decompress_batch(data)))
        raw = self._pending.popleft()
        self._read_epoch = self._ingress_epoch
        if self._timeline is not None:
            self._timeline._record(self.protocol, raw, tick=self._pending_tick)
        return raw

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
        return await self.expect_packet(packet_id, timeout=timeout, match=match)

    def expect_packet(self, packet_id, *, timeout, match=None) -> asyncio.Future[RawPacket]:
        """Subscribe before submission. The caller owns the returned future until cancellation or reply."""
        ids = (packet_id,) if isinstance(packet_id, int) else packet_id
        return self._expect_raw(lambda raw: raw.packet_id in ids and (match is None or match(raw)),
                                timeout=timeout)

    @property
    def batch_ending(self) -> bool:
        """During raw dispatch, whether the current packet ends its receive batch."""
        return not self._pending and not self._replayed

    def _expect_raw(self, match, *, timeout=None) -> asyncio.Future[RawPacket]:
        reader = self._reader_task
        if reader is None:
            raise RuntimeError("packet receiver has not started")
        loop = asyncio.get_running_loop()
        received = loop.create_future()

        def observe(raw):
            if received.done():
                return
            try:
                if match(raw) and not received.done():
                    received.set_result(raw)
            except (Exception, asyncio.CancelledError) as error:
                if not received.done():
                    received.set_exception(error)

        def ended(task):
            if received.done():
                return
            if task.cancelled():
                error = ConnectionError("packet stream closed while waiting")
            elif (cause := task.exception()) is not None:
                error = ConnectionError("packet stream lost while waiting")
                error.__cause__ = cause
            else:
                error = ConnectionError("packet reader stopped while waiting")
            received.set_exception(error)

        def expire():
            if not received.done():
                received.set_exception(TimeoutError())

        def detach(done):
            unsubscribe()
            reader.remove_done_callback(ended)
            if alarm is not None:
                alarm.cancel()
            # A send failure may win a race with a matcher failure.
            if not done.cancelled():
                done.exception()

        alarm = None if timeout is None else loop.call_later(timeout, expire)
        unsubscribe = self.subscribe_raw(observe)
        reader.add_done_callback(ended)
        received.add_done_callback(detach)
        return received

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
        if self._navigation_reader_idle is not None:
            self._navigation_reader_idle.set()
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
                self._dispatching = True
                try:
                    if before_dispatch is not None:
                        await before_dispatch(raw)
                    if self._read_epoch is not None:
                        self._original_dispatch = raw, self._read_epoch
                    try:
                        self._notify(self._subscribers, raw)
                    finally:
                        self._original_dispatch = None
                    while self._waiters:
                        waiter = self._waiters.popleft()
                        if not waiter.done():
                            waiter.set_result(raw)
                            break
                finally:
                    self._dispatching = False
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
