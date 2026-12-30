"""Own the mining turn from transport handoff through receipt and final release."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from .block_data import (
    BlockObservation, BlockUpdate, HASHED_AIR_RUNTIME_ID, HASHED_UNKNOWN_RUNTIME_ID, _SOURCE_WATER_HASH,
)
from .block_location import _cell

_CREATIVE_MINING_OBSERVATION_TIMEOUT = 15

# Exact initial states verified to break into primary-layer source water on 2225.
_SOURCE_WATER_MINING_TARGETS = frozenset({
    3657091594,  # Kelp, kelp_age=0.
    107547877,   # Ice.
    909589632,   # Frosted ice, age=0.
    845428104,   # Sea pickle, cluster_count=0, dead_bit=0.
    274823543,   # Seagrass, sea_grass_type=default.
})


@dataclass(frozen=True, slots=True)
class MiningTarget:
    """Current held block and face requested by the client."""

    position: tuple[int, int, int]
    face: int


_MiningAbortReason = Literal[
    "stopped", "replaced", "timeout", "cancelled", "respawn", "dimension_changed", "disconnected", "closed",
    "failed",
]


@dataclass(frozen=True, slots=True)
class MiningEvent:
    """An observed end to a mining attempt in its original dimension.

    A completed event carries the first observed main-layer air at the target.
    The update can come from any cause. An aborted event carries a local reason.
    """

    kind: Literal["completed", "aborted"]
    dimension_id: int
    target: MiningTarget
    block: BlockObservation | None = None
    reason: _MiningAbortReason | None = None


@dataclass(slots=True, eq=False)
class _MiningAttempt:
    """Stable break identity across face changes, air receipt and delayed STOP."""

    dimension_id: int
    target: MiningTarget
    expiry: asyncio.TimerHandle | None = None
    held: bool = False
    observing: bool = True
    completed: bool = False


class MiningFaceUnavailable(RuntimeError):
    """Automatic face selection could not safely submit START."""

    def __init__(self, status: Literal["excluded", "unknown", "no_sample", "target_changed"]):
        self.status = status
        super().__init__(f"automatic mining face unavailable: {status}")


class MiningAborted(RuntimeError):
    """Mining was interrupted, or an unconfirmed release prevents a new break."""


@dataclass(slots=True)
class _MiningOperation:
    epoch: int
    interrupted: asyncio.Future[str | None] = field(default_factory=asyncio.Future)
    released: asyncio.Future[tuple[bool, int | None, Exception | None]] = field(default_factory=asyncio.Future)
    send_actions: Callable | None = None
    attempt: _MiningAttempt | None = None
    start_submitted: Callable[[], None] | None = None
    release_requested: bool = False
    release_previous_hold: _MiningAttempt | None = None
    pending_release: asyncio.Task | None = None
    successor: asyncio.Future[bool] | None = None
    stop_release: asyncio.Task | None = None
    effect: asyncio.Future[BlockUpdate] = field(default_factory=asyncio.Future)
    water: "_SourceWaterMining | None" = None
    accept_update: Callable[[BlockUpdate], bool] | None = None
    parts: dict = field(default_factory=dict)
    removed: dict = field(default_factory=dict)

    @property
    def accepts_stop(self):
        return not self.effect.done() and not self.interrupted.done()

    @property
    def receipt(self):
        if self.effect.done() and not self.effect.cancelled() and self.effect.exception() is None:
            return self.effect.result()

    def observe(self, updates, *, water_receipt, hashed):
        """A batch can both remove and replace a part before the next await."""
        position = self.attempt.target.position
        for update in updates:
            cell = update.position
            if cell != position and cell not in self.parts:
                continue
            accepted = (self.accept_update(update) if self.accept_update is not None
                        else not hashed or update.runtime_id == HASHED_AIR_RUNTIME_ID)
            if accepted or water_receipt:
                self.removed[cell] = update
            elif self.parts and (update.runtime_id != self.parts[cell] or cell in self.removed):
                raise MiningFaceUnavailable("target_changed")
        if position not in self.removed or self.parts.keys() - self.removed.keys():
            return False
        self.effect.set_result(self.removed[position])
        return True


@dataclass(slots=True, eq=False)
class _SourceWaterMining:
    before: BlockObservation
    automatic_face: bool
    changed: bool = False
    receipt: BlockUpdate | None = None

    def observe(self, runtime_id: int | None, *, direct_update: BlockUpdate | None = None) -> None:
        if not self.changed and runtime_id != self.before.runtime_id:
            self.changed = True
            if runtime_id == _SOURCE_WATER_HASH:
                self.receipt = direct_update


class Mining:
    """The held input can outlive a completed break. Creative observation can outlive input."""

    def __init__(self, world):
        self.world = world
        self._lock = asyncio.Lock()
        self._break: _MiningAttempt | None = None
        self.release_unconfirmed = False
        self._operation: _MiningOperation | None = None
        self._observers: dict[object, Callable[[MiningEvent], None]] = {}
        self._source_water_targets: dict[tuple[int, int, int], set[_SourceWaterMining]] = {}

    @property
    def available(self):
        return not self._lock.locked() and not self.input_held and not self.release_unconfirmed

    def invalidate(self, reason: _MiningAbortReason) -> None:
        self._release_hold()
        operation = self._operation
        if operation is not None:
            self._cancel_mining_successor(operation)
            if not operation.interrupted.done():
                operation.interrupted.set_result(None)
            if operation.pending_release is not None:
                operation.pending_release.cancel()
        self._end_attempt(reason=reason)
        if self._observers and self.world._closed:
            asyncio.get_running_loop().call_soon(self._observers.clear)

    def observe_update(self, update, *, direct):
        for water in self._source_water_targets.get(update.position, ()):
            water.observe(update.runtime_id, direct_update=update if direct else None)
        self._observe_mining_air(update.position)

    def report(self, updates, *, direct):
        operation = self._operation
        if (operation is None or operation.attempt is None or not operation.accepts_stop
                or not direct and not operation.parts):
            return
        water = operation.water
        source = (direct and water is not None and water.receipt is updates[0]
                  and self._attempt is operation.attempt and self.world.life_epoch == operation.epoch)
        try:
            if operation.observe(updates, water_receipt=source, hashed=self.world.hashed_runtime_ids) and source:
                self._end_attempt()
        except (Exception, asyncio.CancelledError) as failure:
            operation.effect.set_exception(failure)

    def observe_section(self, key):
        # A packet can apply multiple descriptions of the same section.
        for position, watches in self._source_water_targets.items():
            x, y, z = position
            if (x >> 4, y >> 4, z >> 4) == key:
                current = self.world.observed_block(position)
                runtime_id = None if current is None else current.runtime_id
                for water in watches:
                    water.observe(runtime_id)
        attempt = self._attempt
        target = self.target if attempt is None else attempt.target
        if target is not None:
            ax, ay, az = target.position
            if (ax >> 4, ay >> 4, az >> 4) == key:
                self._observe_mining_air((ax, ay, az))

    def unload(self, invalidated):
        for (x, _, z), watches in self._source_water_targets.items():
            if invalidated((x >> 4, z >> 4)):
                for water in watches:
                    water.observe(None)

    @property
    def _held(self):
        return self._break if self._break is not None and self._break.held else None

    @property
    def _attempt(self):
        return self._break if self._break is not None and self._break.observing else None

    def _release_hold(self):
        if self._break is not None:
            self._break.held = False
            if not self._break.observing:
                self._break = None

    @property
    def target(self) -> MiningTarget | None:
        held = self._held
        return None if held is None or held.completed else held.target

    @property
    def input_held(self) -> bool:
        # Main-layer air settles the attempt but does not release the input.
        return self._held is not None

    def subscribe(self, callback: Callable[[MiningEvent], None]) -> Callable[[], None]:
        if self.world._closed or self.world.packets._reader_end_result()[0]:
            raise ConnectionError("mining session is closed")
        key = object()
        self._observers[key] = callback

        def unsubscribe():
            self._observers.pop(key, None)

        return unsubscribe

    def _begin_attempt(self, target: MiningTarget) -> _MiningAttempt:
        self._end_attempt(reason="replaced")
        attempt = _MiningAttempt(self.world.dimension_id, target)
        self._break = attempt
        return attempt

    def _end_attempt(
        self, *, block: BlockObservation | None = None, reason: _MiningAbortReason | None = None,
    ) -> None:
        attempt = self._attempt
        if attempt is None:
            return
        attempt.observing = False
        if not attempt.held:
            self._break = None
        if attempt.expiry is not None:
            attempt.expiry.cancel()
        if self._observers and (block is not None or reason is not None):
            loop = asyncio.get_running_loop()
            if attempt.expiry is not None and loop.time() >= attempt.expiry.when():
                return
            target = MiningTarget(tuple(attempt.target.position), attempt.target.face)
            event = MiningEvent("completed" if block is not None else "aborted", attempt.dimension_id,
                                target, block, reason)
            # Finish the packet dispatch or input commit before running caller code.
            loop.call_soon(self._deliver_mining_event, event, tuple(self._observers))

    def _deliver_mining_event(self, event: MiningEvent, registrations: tuple[object, ...]) -> None:
        observers = self._observers
        self.world._notify_observers((observers[key] for key in registrations if key in observers), event)

    def _observe_mining_air(self, position: tuple[int, int, int]) -> None:
        attempt = self._break
        if attempt is None or attempt.completed or attempt.target.position != position:
            return
        block = self.world.observed_block(position)
        if block is not None and block.is_air is True:
            attempt.completed = True
            self._end_attempt(block=block)

    @staticmethod
    def _mining_abort_reason(error: BaseException) -> _MiningAbortReason:
        if isinstance(error, asyncio.CancelledError):
            return "cancelled"
        if isinstance(error, TimeoutError):
            return "timeout"
        if isinstance(error, MiningAborted):
            return "stopped"
        return "failed"

    def _continuable(self, position):
        held = self._held
        if held is not None and not held.completed and held.target.position == position:
            return held

    def _release_mining_actions(self, target: MiningTarget | None = None) -> list:
        if self._held is None:
            return []
        actions = []
        if target is None:
            target = self.target
        if target is not None:
            actions.append(("ABORT_DESTROY_BLOCK", target.position, 0))
        actions.append(("STOP_DESTROY_BLOCK", (0, 0, 0), 0))
        return actions

    def _check_mining_release(self) -> None:
        if self.release_unconfirmed:
            raise MiningAborted("previous mining release is unconfirmed; reconnect before mining")

    async def _submit_mining(
        self, actions, target: MiningTarget | None, epoch: int, *,
        validate: Callable[[], None] | None = None, build_item_use: Callable[[], object] | None = None,
        continuing: _MiningAttempt | None = None, on_commit: Callable[[], None] | None = None,
        send_actions: Callable | None = None,
        submitted: Callable[[], None] | None = None,
    ) -> int:
        self._check_mining_release()
        committed_release = False

        def commit():
            nonlocal committed_release
            self.world.require_life(epoch)
            self._check_mining_release()
            if continuing is not None and self._continuable(target.position) is not continuing:
                raise RuntimeError("mining target changed before continuing")
            if validate is not None:
                validate()
            if continuing is not None:
                continuing.target = target
            else:
                self._release_hold()
                if target is not None:
                    self._begin_attempt(target).held = True
            if on_commit is not None:
                on_commit()
            committed_release = any(action == "STOP_DESTROY_BLOCK" for action, _, _ in actions)

        if send_actions is None:
            send_actions = self.world.movement.send_block_actions
        try:
            tick = await send_actions(actions, before_send=commit, build_item_use=build_item_use)
            if submitted is not None:
                submitted()
            return tick
        except (Exception, asyncio.CancelledError):
            if committed_release:
                # Submission may already have written STOP. Do not retry it or
                # assume a dimension/respawn update acknowledged player input.
                self.release_unconfirmed = True
            raise

    async def start_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        return await self._hold_mining(MiningTarget(position, face), continuing=False)

    async def continue_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        return await self._hold_mining(MiningTarget(position, face), continuing=True)

    async def _hold_mining(self, target: MiningTarget, *, continuing: bool) -> int:
        epoch = self.world.life_epoch
        held = self._continuable(target.position) if continuing else None
        async with self._lock:
            self.world.require_life(epoch)
            if continuing and held is None:
                held = self._continuable(target.position)
            if held is not None:
                actions = [("CONTINUE_DESTROY_BLOCK", target.position, target.face)]
            else:
                actions = self._release_mining_actions()
                actions.append(("START_DESTROY_BLOCK", target.position, target.face))
            try:
                return await self._submit_mining(
                    actions, target, epoch, validate=lambda: self.world._observed_mining_input(target, allow_edge_hit=True),
                    continuing=held,
                )
            except (Exception, asyncio.CancelledError) as error:
                if self._held is not None and self._held.target is target:
                    self._end_attempt(reason=self._mining_abort_reason(error))
                raise

    def _interrupt_mining(self, operation: _MiningOperation, reason: Literal["stopped", "replaced"]) -> None:
        if operation.accepts_stop:
            operation.release_requested = True
            operation.interrupted.set_result(reason)
            if operation.attempt is not None and self._attempt is operation.attempt:
                self._end_attempt(reason=reason)

    def _finish_mining_turn(self) -> None:
        operation = self._operation
        if operation is not None and operation.successor is not None:
            # Pass the already-held lock ahead of the ordinary FIFO waiters.
            operation.successor.set_result(True)
        else:
            self._operation = None
            self._lock.release()

    def _cancel_mining_successor(self, operation: _MiningOperation) -> None:
        successor, operation.successor = operation.successor, None
        if successor is not None:
            if successor.done():
                # The predecessor has already passed the lock to this reservation.
                self._finish_mining_turn()
            else:
                successor.set_result(False)

    async def _acquire_mining_replacement(self, epoch: int) -> None:
        operation = self._operation
        if operation is None or operation.epoch != epoch:
            await self._lock.acquire()
            return
        successor = asyncio.get_running_loop().create_future()
        previous, operation.successor = operation.successor, successor
        if previous is not None:
            if previous.done():
                # The previous reservation was granted but had not taken the turn.
                successor.set_result(True)
            else:
                previous.set_result(False)
        # A matched update still wins, and its release now belongs to the handoff.
        operation.release_requested = True
        self._interrupt_mining(operation, "replaced")
        try:
            granted = await asyncio.shield(successor)
            self.world.require_life(epoch)
            if not granted or operation.successor is not successor:
                raise MiningAborted("mining replacement was interrupted before START")
            _, _, failure = operation.released.result()
            if failure is not None:
                raise failure
        except BaseException:
            if operation.successor is successor:
                self._cancel_mining_successor(operation)
            raise
        operation.successor = None

    async def _settle_granted_stop(self, operation: _MiningOperation) -> None:
        try:
            await self._settle_mining(operation, (), False, None)
        except Exception:
            # Stop callers and any next replacement read the release receipt.
            pass
        finally:
            operation.stop_release = None
            self._finish_mining_turn()

    async def stop_mining(self) -> int | None:
        epoch = self.world.life_epoch
        previous_hold = None
        operation = self._operation
        if operation is not None:
            self.world.require_life(operation.epoch)
            held = self._held
            successor = operation.successor
            if (operation.attempt is None and held is not None and not held.completed and successor is not None
                    and successor.done() and operation.released.result() == (False, None, None)):
                # Keep the granted turn while the explicitly stopped hold releases.
                operation.successor = None
                operation = self._operation = _MiningOperation(
                    epoch,
                    release_requested=True, release_previous_hold=held,
                )
                operation.effect.cancel()
                self._end_attempt(reason="stopped")
                operation.stop_release = asyncio.create_task(self._settle_granted_stop(operation))
            else:
                self._cancel_mining_successor(operation)
                if operation.attempt is None:
                    # An explicit stop also releases a hold that predates this call.
                    previous_hold = held
                    operation.release_previous_hold = previous_hold
                    operation.release_requested = True
                    self._end_attempt(reason="stopped")
                self._interrupt_mining(operation, "stopped")
            submitted, tick, failure = await asyncio.shield(operation.released)
            if not submitted:
                self.world.require_life(operation.epoch)
            if failure is not None:
                raise failure
            if submitted or previous_hold is None:
                return tick

        async with self._lock:
            self.world.require_life(epoch)
            if previous_hold is not None and self._held is not previous_hold:
                return None
            actions = self._release_mining_actions()
            if not actions:
                self._end_attempt(reason="stopped")
                return None
            return await self._submit_mining(actions, None, epoch,
                                             on_commit=lambda: self._end_attempt(reason="stopped"))

    async def finish_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Submit a creative break using the server-reported game type."""
        b = self.world.packets.protocol.binding
        target = MiningTarget(position, face)
        epoch = self.world.life_epoch
        async with self._lock:
            self.world.require_life(epoch)
            actions = []
            continued = None
            attempt = None

            def build_item_use():
                nonlocal continued
                self.world.require_life(epoch)
                if self.world._player_game_type != "CREATIVE":
                    raise RuntimeError("instant break requires server-reported creative mode")
                block, eye, click = self.world._observed_mining_input(target)
                # The old block can complete and be replaced while we wait for the input lock.
                active = self._continuable(position)
                if active is not None and active is self._attempt:
                    continued = active
                else:
                    actions.extend(self._release_mining_actions())
                    actions.append(("START_DESTROY_BLOCK", position, face))
                actions.extend((("CONTINUE_DESTROY_BLOCK", position, face),
                                ("PREDICT_DESTROY_BLOCK", position, face)))
                slot = self.world.inventory.selected_slot
                transaction = b.ItemUseInventoryTransaction(
                    transaction=b.InventoryTransaction(actions=[]),
                    action_type=b.ItemUseInventoryTransaction.ActionType.DESTROY,
                    trigger_type=b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT,
                    pos=b.BlockPos(x=position[0], y=position[1], z=position[2]),
                    face=face, slot=slot, hand=b.HandSlot.MAINHAND,
                    item=self.world.inventory.item_or_empty(slot),
                    from_pos=b.Vec3(x=eye[0], y=eye[1], z=eye[2]),
                    click_pos=b.Vec3(x=click[0], y=click[1], z=click[2]),
                    target_block_id=block.runtime_id,
                    client_predicted_result=b.ItemUseInventoryTransaction.PredictedResult.SUCCESS,
                    client_cooldown_state=b.ItemUseInventoryTransaction.ClientCooldownState.OFF,
                )
                return b.PackedItemUseLegacyInventoryTransaction(
                    id=b.ItemStackLegacyRequestId(raw_id=0), slots=None, transaction=transaction,
                )

            def commit():
                nonlocal attempt
                attempt = self._begin_attempt(target) if continued is None else continued

            def expire():
                if self._attempt is attempt:
                    self._end_attempt()

            try:
                tick = await self._submit_mining(actions, None, epoch, build_item_use=build_item_use, on_commit=commit)
            except (Exception, asyncio.CancelledError) as error:
                if self._attempt is attempt:
                    self._end_attempt(reason=self._mining_abort_reason(error))
                raise
            if attempt is not None and self._attempt is attempt:
                attempt.expiry = asyncio.get_running_loop().call_later(_CREATIVE_MINING_OBSERVATION_TIMEOUT, expire)
            return tick

    def _watch_source_water_target(self, water: _SourceWaterMining) -> Callable[[], None]:
        position = water.before.position
        targets = self._source_water_targets.setdefault(position, set())
        targets.add(water)

        def unsubscribe():
            targets.remove(water)
            if not targets:
                del self._source_water_targets[position]

        return unsubscribe

    async def mine_block(
        self, position: tuple[int, int, int], *, face: int | None = 1, timeout: float = 15,
        replace_current: bool = False, allow_source_water: bool = False,
        before_start: Callable[[], None] | None = None,
        _prepare_start: Callable[[], None] | None = None,
        _accept_update: Callable[[BlockUpdate], bool] | None = None,
        _send_actions: Callable | None = None,
        _advance: Callable | None = None,
        _outline_at=None,
        _paired_break: tuple[BlockObservation, ...] = (),
        _start_submitted: Callable[[], None] | None = None,
        _continue_guard: Callable[[], bool] | None = None,
    ) -> BlockUpdate:
        """Hold a server-authoritative break until a block update is observed.

        On hashed-runtime-ID worlds, require an air update. Palette-ID worlds
        return the first matching update; callers must interpret its runtime ID.
        Opt in to source-water receipts for verified 2225 hashed states.
        One deadline covers acquiring ownership, starting, and observing the break.
        A timed-out or cancelled break that already started is aborted.
        An explicit stop or replacement raises MiningAborted. If a release
        entered submission but did not return, reconnect before mining again.
        """
        epoch = self.world.life_epoch
        self.world.require_life(epoch)
        self._check_mining_release()
        if allow_source_water and (self.world._protocol != 2225 or self.world._custom_blocks or not self.world.hashed_runtime_ids):
            raise ValueError("source-water mining requires the verified protocol 2225 hashed block palette")
        prepare_start = _prepare_start
        automatic_face = face is None
        water = None
        unsubscribe = None
        async with asyncio.timeout(timeout) as budget:
            def check_start():
                self.world.require_life(epoch)
                deadline = budget.when()
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("mining timed out before submitting START")

            if face is None:
                match = self.world._sample_mining_face(position, encoded=True, outline_at=_outline_at)
                if match.status != "hit":
                    raise MiningFaceUnavailable(match.status)
                position = match.position
                face = match.face
                before = self.world.observed_block(position)

                def prepare_automatic_start():
                    check_start()
                    current = self.world.observed_block(position)
                    if current is None or (self.world.hashed_runtime_ids and current.runtime_id == HASHED_UNKNOWN_RUNTIME_ID):
                        raise MiningFaceUnavailable("unknown")
                    if current != before:
                        raise MiningFaceUnavailable("target_changed")
                    if not self.world.movement._can_send_input:
                        raise MiningFaceUnavailable("unknown")
                    if _prepare_start is not None:
                        _prepare_start()
                    self.world._aim_mining_face(position, face, match.click_pos, encoded=True, outline_at=_outline_at)

                prepare_start = prepare_automatic_start
                if replace_current and (before is None or before.is_air is not False or before.runtime_id is None):
                    raise MiningFaceUnavailable("unknown")
            elif replace_current:
                position = _cell(position, label="mining position")
                if type(face) is not int:
                    raise ValueError("mining face must be between 0 and 5")
                target = MiningTarget(position, face)

                def observe_replacement_target():
                    check_start()
                    if not self.world.movement._can_send_input:
                        raise RuntimeError("player input is unavailable for mining")
                    return self.world._observed_mining_input(target, allow_edge_hit=True)[0]

                before = observe_replacement_target()

                def prepare_replacement_start():
                    if observe_replacement_target() != before:
                        raise ValueError("mining replacement target changed")
                    if _prepare_start is not None:
                        _prepare_start()

                prepare_start = prepare_replacement_start

            if allow_source_water:
                position = _cell(position, label="mining position")
                original = self.world.observed_block(position)
                if original is not None and original.runtime_id in _SOURCE_WATER_MINING_TARGETS:
                    water = _SourceWaterMining(original, automatic_face)
                    unsubscribe = self._watch_source_water_target(water)

            try:
                if _send_actions is not None:
                    # Navigation already owns movement. Never queue behind a
                    # miner which can be holding this lock while awaiting input.
                    if not self.available:
                        raise MiningAborted("another mining action owns the input")
                    async with asyncio.timeout(0):
                        await self._lock.acquire()
                elif replace_current:
                    check_start()
                    await self._acquire_mining_replacement(epoch)
                else:
                    await self._lock.acquire()
            except BaseException:
                if unsubscribe is not None:
                    unsubscribe()
                raise
        try:
            self.world.require_life(epoch)
            operation = self._operation = _MiningOperation(
                epoch, send_actions=_send_actions, start_submitted=_start_submitted,
                water=water, accept_update=_accept_update, parts={part.position: part.runtime_id for part in _paired_break},
            )
            return await self._mine_observed(
                MiningTarget(position, face), budget.when(), operation, prepare_start, before_start,
                _advance, _continue_guard,
            )
        finally:
            if unsubscribe is not None:
                unsubscribe()
            self._finish_mining_turn()

    async def _mine_observed(self, target, deadline, operation, prepare_start, before_start,
                             advance, continue_guard) -> BlockUpdate:
        water = operation.water
        position, face = target.position, target.face
        loop = asyncio.get_running_loop()
        epoch = operation.epoch
        owner = asyncio.current_task()
        initial_cancellations = owner.cancelling()

        def check_water_target():
            current = self.world.observed_block(position)
            if not water.changed and current == water.before:
                return
            if water.automatic_face:
                if current is None or current.runtime_id == HASHED_UNKNOWN_RUNTIME_ID:
                    raise MiningFaceUnavailable("unknown")
                raise MiningFaceUnavailable("target_changed")
            raise ValueError("mining target changed before START")

        def start():
            check_interruption()
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError("mining timed out before submitting START")
            if water is not None:
                check_water_target()
            if before_start is not None:
                before_start()

        def remember_attempt():
            operation.attempt = self._attempt

        def check_interruption():
            # The private START task can acquire the input lock before the
            # cancelled lock owner gets a chance to cancel it.
            if owner.cancelling() > initial_cancellations:
                raise asyncio.CancelledError
            self.world.require_life(epoch)
            if operation.interrupted.done():
                if operation.interrupted.result() == "replaced":
                    raise MiningAborted("mining replaced by a new mine_block call")
                raise MiningAborted("mining stopped by stop_mining")

        def check_guard():
            if continue_guard is None or not operation.accepts_stop:
                return
            try:
                allowed = continue_guard() is True
            except BaseException:
                self._interrupt_mining(operation, "stopped")
                raise
            if not allowed:
                # This owner keeps the mining turn until its ordinary release.
                self._interrupt_mining(operation, "stopped")
                check_interruption()

        async def wait_stage(task, advance=None):
            while not task.done():
                poll = operation.accepts_stop and (advance is not None or continue_guard is not None)
                ready, _ = await asyncio.wait(
                    (task, operation.interrupted), return_when=asyncio.FIRST_COMPLETED,
                    timeout=.05 if poll else None,
                )
                check_interruption()
                if not ready:
                    check_guard()
                    if advance is not None and operation.accepts_stop:
                        await advance()
            check_interruption()
            return task.result()

        def prepare():
            check_interruption()
            if water is not None and water.automatic_face:
                check_water_target()
            if prepare_start is not None:
                prepare_start()

        def end_attempt(error=None):
            if operation.attempt is not None and self._attempt is operation.attempt:
                self._end_attempt(reason=None if error is None else self._mining_abort_reason(error))

        submission = None
        update = None
        error = None
        try:
            async with asyncio.timeout_at(deadline):
                check_interruption()
                actions = self._release_mining_actions()
                actions.append(("START_DESTROY_BLOCK", position, face))
                submission = asyncio.create_task(self._submit_mining(
                    actions, target, epoch, validate=start, build_item_use=prepare, on_commit=remember_attempt,
                    send_actions=operation.send_actions,
                    submitted=operation.start_submitted,
                ))
                await wait_stage(submission)
                update = await wait_stage(operation.effect, advance)
            self.world.require_life(epoch)
        except BaseException as failure:
            error = failure
            end_attempt(failure)
            raise
        finally:
            pending = (operation.effect,) if submission is None else (operation.effect, submission)
            for task in pending:
                task.cancel()
            def keep_release_evidence(failure):
                submitted, tick, _ = operation.released.result()
                if submitted and tick is None:
                    failure.mining_release_unconfirmed = True
                    if operation.receipt is not None:
                        failure.break_receipt = operation.receipt

            try:
                await self._settle_mining(operation, pending, update is not None, error)
            except (Exception, asyncio.CancelledError) as cleanup_error:
                keep_release_evidence(cleanup_error)
                end_attempt(cleanup_error)
                raise
            else:
                if error is not None:
                    keep_release_evidence(error)
            finally:
                end_attempt()
        return update

    async def _settle_mining(
        self, operation: _MiningOperation, pending: tuple[asyncio.Future, ...],
        succeeded: bool, error: BaseException | None,
    ) -> None:
        submitted = False

        def commit_release():
            nonlocal submitted
            submitted = True
            operation.pending_release = None

        async def release_input():
            await asyncio.gather(*pending, return_exceptions=True)
            held = self._held
            if (self.world.life_epoch != operation.epoch or held is None
                    or (held is not operation.attempt and held is not operation.release_previous_hold)):
                return None
            # The observed break can end before the server's held input is released.
            release = held.target if succeeded or operation.release_requested else None
            operation.pending_release = asyncio.current_task()
            try:
                return await self._submit_mining(
                    self._release_mining_actions(release), None, operation.epoch, validate=commit_release,
                    send_actions=operation.send_actions,
                )
            except asyncio.CancelledError:
                self.world.require_life(operation.epoch)
                raise
            finally:
                operation.pending_release = None

        # Keep the mining lock until the release settles, even when the caller
        # cancels after an independent stop has already been accepted.
        cleanup = asyncio.create_task(release_input())
        cancelled = None
        tick = failure = None
        try:
            while not cleanup.done():
                try:
                    await asyncio.wait((cleanup,))
                except asyncio.CancelledError as cancellation:
                    cancelled = cancellation
                    if not operation.release_requested:
                        cleanup.cancel()
            if cancelled is None or not cleanup.cancelled():
                tick = cleanup.result()
        except Exception as cleanup_error:
            failure = cleanup_error
            primary = cancelled if cancelled is not None else error
            if primary is None:
                raise
            # A lost transport may also reject ABORT. Keep the cause.
            primary.add_note(f"mining abort failed: {cleanup_error!r}")
        finally:
            operation.released.set_result((submitted, tick, failure))
        if cancelled is not None:
            raise cancelled
        if error is None:
            self.world.require_life(operation.epoch)
