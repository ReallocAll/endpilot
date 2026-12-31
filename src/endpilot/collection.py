"""Collect supplied blocks and drops using their observed world and pickup evidence."""

import asyncio
from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import partial
import math
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .block_location import _cell
from ._drop_attempt import _DropAttempt
from .blocks import BlockObservation, BlockSearchResult, Blocks, MiningTarget
from .collection_action import _BlockAttempt, _CollectionCutoffs, _CollectionSupply, _settled_refill_miss
from .collection_storage import CollectionStorage
from .collection_receipts import BlockCollection, DropCollection, _SelectedDrops
from .entities import Entities
from .entity_state import EntityState
from .harvest import HarvestToolChest, HarvestTools
from .movement import Movement
from .pickup_inventory import PickupInventory

if TYPE_CHECKING:
    from .client import Client


@dataclass(frozen=True, slots=True)
class BlockCollectionBatch:
    """Ordered admitted positions and evidence collected before the batch ended.

    Results are the attempted prefix. An exception's collection_progress can
    also carry evidence from the interrupted target in active.
    """

    dimension_id: int
    positions: tuple[tuple[int, int, int], ...]
    results: tuple[BlockCollection, ...]
    active: BlockCollection | None = None


class CollectionTargetQueue:
    """Append coordinates to one active collect_targets call on its event loop."""

    def __init__(self) -> None:
        self._used = False
        self._admit: Callable[[Iterable[tuple[int, int, int]]], tuple[tuple[int, int, int], ...]] | None = None

    def extend(self, positions: Iterable[tuple[int, int, int]]) -> tuple[tuple[int, int, int], ...]:
        """Validate positions and return the new targets admitted in input order."""
        admit = self._admit
        if admit is None:
            raise RuntimeError("collection target queue is not open")
        return admit(positions)

    def _require_unused(self) -> None:
        if self._used:
            raise RuntimeError("collection target queue has already been used")

    def _bind(self) -> None:
        self._require_unused()
        self._used = True

    def _seal(self) -> None:
        self._admit = None


type _CollectionStop = Literal["count_reached", "target_stopped", "work_timeout", "candidates_exhausted", "interrupted"]


@dataclass(frozen=True, slots=True, kw_only=True)
class CountedBlockCollection(BlockCollectionBatch):
    """Admitted candidates and confirmed main-inventory gains for one item ID.

    stop_reason describes the batch loop, independent of search coverage
    and any outstanding effect or release. source_blocks holds the radius
    selectors as supplied. Vein searches use a seed instead.
    Radius candidates are ordered by admission round, then by search order.
    """

    item_id: int
    requested_count: int
    collected_count: int
    stop_reason: _CollectionStop
    source_blocks: tuple[str | int, ...] | None
    search_complete: bool | None = None


_Target = tuple[int, int, int] | EntityState
_Collection = BlockCollection | DropCollection


@dataclass(frozen=True, slots=True)
class MixedCollectionBatch:
    """Ordered targets and the attempted prefix of a mixed collection."""

    dimension_id: int
    targets: tuple[_Target, ...]
    results: tuple[_Collection, ...]
    active: _Collection | None = None


class _BatchProgress:
    allow_kelp = True
    item_id = remaining_count = None
    refresh = False

    def __init__(self, dimension_id, positions):
        self.settle = False
        self.pickup_moved = False
        self.dimension_id = dimension_id
        self.positions = positions
        self.results: list[_Collection] = []
        self.active: _Collection | None = None

    def mark_pickup(self, moved=True):
        self.pickup_moved = moved

    def commit(self, result):
        self.results.append(result)
        self.active = None
        if isinstance(result, DropCollection):
            self.settle |= self.pickup_moved
            return result.status == "picked_up"
        if result.approach is not None or result.status != "target_changed":
            stored = result.storage_attempt is not None and result.storage_attempt.stop_reason == "complete"
            self.settle = result.status == "collected" and (self.pickup_moved or stored)
        return result.status == "collected" and not result.release_unconfirmed and not result.effect_unconfirmed

    def snapshot(self) -> BlockCollectionBatch:
        return BlockCollectionBatch(self.dimension_id, self.positions, tuple(self.results), self.active)


class _CountedProgress(_BatchProgress):
    allow_kelp = False

    @property
    def remaining_count(self):
        return self.requested_count - self.collected_count

    def __init__(self, dimension_id: int, item_id: int, requested_count: int, refresh: bool, *, bot=None):
        super().__init__(dimension_id, ())
        self.refresh = refresh
        self.item_id = item_id
        self.requested_count = requested_count
        self.collected_count = 0
        self.search_complete: bool | None = None
        self.bot = bot
        self.pickups: PickupInventory | None = None
        self.pending = {}

    def defer_drop(self, result):
        """Keep the original unit drop bound across subsequent mining starts."""
        token = result.pending_pickup
        if (self.bot is None or not result.timed_out or result.release_unconfirmed or result.effect_unconfirmed
                or result.mining_start_submitted is not True or result.inventory_delta != 0
                or result.collector_id is not None or result.confirmed_takes or token is None
                or token.item.item_network_id != self.item_id or token.item.item_count != 1
                or token.take is not None or token.live_item is None
                or self.bot.inventory_observation_epoch is None):
            return False
        if self.pickups is None:
            self.pickups = PickupInventory(self.bot, self.item_id)
        self.pending[len(self.results) - 1] = token
        self.pickups.max_pending = len(self.pending) + 1
        self.settle = True
        return True

    def reconcile(self, current=()):
        """Balance old and current Takes across the gaps between source observations."""
        if self.pickups is None:
            return True, current
        late = {id(take): (i, take) for i, token in self.pending.items()
                if token.current and (take := token.own_take) is not None}
        gains = self.pickups.read([*current, *(take for _, take in late.values())], allow_stacks=True)
        if gains is None:
            return False, ()
        matched = []
        for gain in gains:
            key = id(gain.take)
            if key not in late:
                matched.append(gain.take)
                continue
            index, take = late[key]
            self.pending.pop(index)
            self.results[index] = replace(
                self.results[index], status="collected", confirmed_takes=(take,), pending_pickup=None,
                collector_id=take.collector_runtime_id, inventory_delta=gain.after - gain.before,
            )
            self.collected_count += gain.after - gain.before
        if not self.pickups.empty or len(matched) != len(current):
            return False, tuple(matched)
        for index, token in tuple(self.pending.items()):
            if not token.current or token.own_take is not None:
                return False, tuple(matched)
            if token.take is not None:
                self.results[index] = replace(
                    self.results[index], status="taken_by_other", pending_pickup=None,
                    collector_id=token.take.collector_runtime_id,
                )
                del self.pending[index]
            elif token.live_item is None:
                return False, tuple(matched)
        if not self.pending:
            self.pickups.close()
            self.pickups = None
        return True, current

    def check_result(self, result):
        balanced, confirmed = self.reconcile(result.confirmed_takes)
        if balanced:
            return result
        # A trailing unmatched event does not erase settled earlier pickups.
        return replace(result, status="inventory_unconfirmed", confirmed_takes=confirmed, inventory_delta=None)

    def commit(self, result):
        result = self.check_result(result)
        previous_settle = self.settle
        success = super().commit(result)
        received = result.confirmed_item_count(self.item_id)
        self.collected_count += received
        if self.remaining_count <= 0:
            return False
        if result.status == "pickup_unconfirmed":
            return self.defer_drop(result)
        if result.status == "taken_by_other":
            # A lost drop ends this source, not a request for an item count.
            # Never treat an unrelated inventory gain as a settled miss.
            self.settle = True
            return (not received and result.inventory_delta == 0 and not result.timed_out
                    and result.mining_start_submitted is True and not result.release_unconfirmed
                    and not result.effect_unconfirmed)
        if result.status in ("unreachable", "range_limited"):
            # A failed face search belongs to this candidate. A trip to a
            # chest or a partial move instead leaves a new stance to assess.
            route = result.approach.navigation_result if result.approach else None
            self.settle = previous_settle
            return (route is not None and route.status == result.status and route.reason is None
                    and route.motion_outcome == "not_started" and not route.edit_receipts
                    and result.mining_start_submitted is False and not result.release_unconfirmed
                    and result.tool_acquisition is None and result.storage_attempt is None)
        if result.status == "target_changed":
            acquisition = result.tool_acquisition
            attempted = result.tool_refill_attempts or (self.refresh and acquisition is not None)
            return (not attempted or _settled_refill_miss(acquisition)
                    or acquisition is not None and acquisition.status == "equipped")
        return success and not result.timed_out and received > 0

    def snapshot(self, stop: _CollectionStop, source_blocks) -> CountedBlockCollection:
        if self.active is not None:
            self.active = self.check_result(self.active)
        else:
            # The connection reader can deliver a late pickup while the
            # action's cancellation and disconnect watchers are closing.
            self.reconcile()
            if stop != "interrupted" and self.remaining_count <= 0:
                stop = "count_reached"
        active_count = 0 if self.active is None else self.active.confirmed_item_count(self.item_id)
        return CountedBlockCollection(
            self.dimension_id, self.positions, tuple(self.results), self.active,
            item_id=self.item_id, requested_count=self.requested_count,
            collected_count=self.collected_count + active_count,
            stop_reason=stop, source_blocks=source_blocks, search_complete=self.search_complete,
        )


class _MixedProgress(_BatchProgress):
    allow_kelp = False

    def snapshot(self) -> MixedCollectionBatch:
        return MixedCollectionBatch(self.dimension_id, self.positions, tuple(self.results), self.active)


class _BlockCollector:
    def __init__(self, blocks: Blocks, movement: Movement, entities: Entities, harvest: HarvestTools):
        self.blocks = blocks
        self.movement = movement
        self.entities = entities
        self.harvest = harvest
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def interaction_idle(self) -> bool:
        return not self._closed and not self._lock.locked()

    def close(self) -> None:
        self._closed = True

    def _check_connection(self) -> None:
        if self.movement._server_disconnected:
            raise ConnectionError("server disconnected while collecting a block")
        if self._closed:
            raise ConnectionError("block collection session is closed")

    async def collect(self, position, *, ticks, search_radius, timeout, prefer_current=False, route_guard=None, rules=None):
        if not isinstance(prefer_current, bool):
            raise TypeError("expected boolean prefer_current")
        if not (0 <= ticks < math.inf and 0 <= search_radius < math.inf):
            raise ValueError("expected finite nonnegative movement limits")
        return await self._collect_single(_cell(position), timeout, route_guard, ticks=ticks,
                                          search_radius=search_radius, prefer_current=prefer_current, rules=rules)

    async def collect_target_at_stance(
        self, target: MiningTarget, *, stand_position: tuple[int, int, int], expected_item_id: int,
        timeout: float, route_guard=None, pickup_wait_timeout: float | None = None,
    ) -> BlockCollection:
        if (pickup_wait_timeout is not None and
                (isinstance(pickup_wait_timeout, bool) or not math.isfinite(pickup_wait_timeout)
                 or pickup_wait_timeout < 0)):
            raise ValueError("pickup_wait_timeout must be finite and nonnegative")
        return await self._collect_single(_cell(target.position), timeout, route_guard,
                                          fixed=(_cell(stand_position), target.face), requested_drop_id=expected_item_id,
                                          pickup_wait_timeout=pickup_wait_timeout)

    async def _collect_single(self, position, timeout, route_guard, *, fixed=None, **ordinary):
        """Own the target snapshot, queue, absolute deadline and cancellation through START."""
        self._check_connection()
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        if route_guard is not None and not callable(route_guard):
            raise TypeError("expected a callable route_guard")
        deadline = monotonic() + timeout
        before = self.blocks.observed_block(position)
        dimension, epoch = self.blocks.dimension_id, self.blocks.life_epoch
        caller = asyncio.current_task()
        cancellations = caller.cancelling()

        def current(route):
            if caller.cancelling() > cancellations:
                raise asyncio.CancelledError
            return route_guard is None or route_guard(route) is True

        attempt = _BlockAttempt(
            self, position, before, dimension, epoch, timeout=timeout, fixed=fixed,
            route_guard=current, cutoffs=_CollectionCutoffs(mining=deadline), **ordinary,
        )

        async def collect_owned():
            try:
                async with asyncio.timeout(attempt.remaining()):
                    await self._lock.acquire()
            except TimeoutError:
                return attempt.not_started("budget_exhausted")
            try:
                self.blocks.require_life(epoch)
                return await attempt.run()
            finally:
                self._lock.release()

        return await self._run(collect_owned())

    async def collect_targets(
        self, bot: "Client", positions: Iterable[tuple[int, int, int]], *, count: int | None = None,
        ticks: int = 160, search_radius: int = 8, timeout: float = 15, tool_chest: HarvestToolChest | None = None,
        tool_chests: Sequence[HarvestToolChest] | None = None, storage: CollectionStorage | None = None,
        requested_drop_id: int | None = None, additions: CollectionTargetQueue | None = None,
        target_start_timeout: float | None = None, pickup_wait_timeout: float | None = None,
        break_start_timeout: float | None = None, drop_follow_start_timeout: float | None = None,
        work_timeout: float | None = None, rules=None,
    ) -> BlockCollectionBatch:
        cutoffs = _CollectionCutoffs.from_timeouts(
            work_timeout, target_start_timeout, pickup_wait_timeout, break_start_timeout, drop_follow_start_timeout)
        if additions is not None:
            if not isinstance(additions, CollectionTargetQueue):
                raise TypeError("additions must be a CollectionTargetQueue")
            additions._require_unused()
        if count is not None and (not isinstance(count, int) or count < 0):
            raise ValueError("collection count must be a nonnegative integer")
        supply = _CollectionSupply.authorize(bot, tool_chest, tool_chests, storage, timeout)
        positions = tuple(dict.fromkeys(map(_cell, positions)))[:count]
        progress = _BatchProgress(self.blocks.dimension_id, positions)
        seal = None
        try:
            self._check_connection()
            if additions is not None:
                additions._bind()
                seal = additions._seal
            if not positions:
                return progress.snapshot()

            epoch = self.blocks.life_epoch
            before = tuple(self.blocks.observed_block(position) for position in positions)
            targets = zip(positions, before, strict=True)
            if additions is not None:
                pending = list(targets)
                admitted = set(positions)
                owner = asyncio.current_task()
                loop = asyncio.get_running_loop()
                if owner is None:
                    raise RuntimeError("a collection target queue requires an asyncio task")
                initial_cancellations = owner.cancelling()
                if initial_cancellations:
                    # Deliver pending cancellation before admitting work. Handled cancellations can leave a count.
                    await asyncio.sleep(0)
                    initial_cancellations = owner.cancelling()
                    self._check_connection()
                    self.blocks.require_life(epoch)

                def require_active():
                    if asyncio.get_running_loop() is not loop:
                        raise RuntimeError("collection target queue belongs to another event loop")
                    if owner.cancelling() > initial_cancellations or owner.done():
                        additions._seal()
                        raise RuntimeError("collection target queue is not open")
                    try:
                        self._check_connection()
                        self.blocks.require_life(epoch)
                    except (ConnectionError, RuntimeError) as error:
                        additions._seal()
                        raise RuntimeError("collection target queue is no longer active") from error
                    if cutoffs.target_expired():
                        additions._seal()
                        raise RuntimeError("collection target start deadline has expired")

                def admit(extra):
                    require_active()
                    supplied = tuple(dict.fromkeys(map(_cell, extra)))
                    require_active()
                    remaining = None if count is None else count - len(admitted)
                    accepted = tuple(position for position in supplied if position not in admitted)[:remaining]
                    snapshots = [(position, self.blocks.observed_block(position)) for position in accepted]
                    pending.extend(snapshots)
                    admitted.update(accepted)
                    progress.positions += accepted
                    return accepted

                additions._admit = admit
                targets = pending

            async def collect_batch():
                try:
                    await self._collect_batch(
                        bot, progress, targets, epoch, ticks=ticks, search_radius=search_radius, timeout=timeout,
                        supply=supply,
                        requested_drop_id=requested_drop_id, cutoffs=cutoffs, rules=rules,
                    )
                finally:
                    if seal is not None:
                        seal()

            await self._run(collect_batch(), before_cleanup=seal)
        except (Exception, asyncio.CancelledError) as error:
            error.collection_progress = progress.snapshot()
            raise
        finally:
            if seal is not None:
                seal()
        return progress.snapshot()

    async def collect_by_count(
        self, bot: "Client", names: str | int | Iterable[str] | Iterable[int], *, item_id: int, count: int,
        radius: int = 16, refresh_candidates: bool = False, wait_for_candidates: bool = False,
        rules=None, work_timeout: float | None = None, ticks: int = 160, search_radius: int = 8, timeout: float = 15,
        tool_chest: HarvestToolChest | None = None, tool_chests: Sequence[HarvestToolChest] | None = None,
        storage: CollectionStorage | None = None,
    ) -> CountedBlockCollection:
        center = None
        selectors = (names,) if isinstance(names, (str, int)) else tuple(names)

        def find_candidates() -> BlockSearchResult:
            nonlocal center
            search = self.blocks.find_blocks(selectors, radius=radius, limit=None, center=center)
            center = search.center
            return search

        return await self._collect_counted(
            bot, find_candidates, source_blocks=selectors, refresh_candidates=refresh_candidates,
            wait_for_candidates=wait_for_candidates, work_timeout=work_timeout, rules=rules,
            item_id=item_id, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage,
        )

    async def collect_vein_by_count(
        self, bot: "Client", seed: tuple[int, int, int], *, item_id: int, count: int,
        max_blocks: int, max_distance: int, flood_radius: int, ticks: int, search_radius: int, timeout: float,
        tool_chest: HarvestToolChest | None = None, tool_chests: Sequence[HarvestToolChest] | None = None,
        storage: CollectionStorage | None = None, rules=None,
    ) -> CountedBlockCollection:
        return await self._collect_counted(
            bot, partial(self.blocks.find_block_vein, seed, max_blocks=max_blocks, max_distance=max_distance,
                         flood_radius=flood_radius),
            item_id=item_id, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage, rules=rules,
        )

    async def _collect_counted(
        self, bot: "Client", find_candidates: Callable[[], BlockSearchResult], *, item_id: int, count: int,
        ticks: int, search_radius: int, timeout: float, tool_chest: HarvestToolChest | None,
        tool_chests: Sequence[HarvestToolChest] | None, storage: CollectionStorage | None,
        source_blocks: tuple[str | int, ...] | None = None,
        refresh_candidates: bool = False, wait_for_candidates: bool = False, work_timeout: float | None = None, rules=None,
    ) -> CountedBlockCollection:
        if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id == 0:
            raise ValueError("collection item ID must be a nonzero integer")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValueError("collection count must be a positive integer")
        if type(wait_for_candidates) is not bool:
            raise TypeError("wait_for_candidates must be a bool")
        cutoffs = _CollectionCutoffs.from_timeouts(work_timeout, None, None, None, None)
        supply = _CollectionSupply.authorize(bot, tool_chest, tool_chests, storage, timeout)
        # A transfer can change the same inventory without a Take. Keep
        # batches with authorized chest writes on their per-source receipts.
        progress = _CountedProgress(self.blocks.dimension_id, item_id, count, refresh_candidates,
                                    bot=None if supply.chests or supply.storage else bot)
        seen: set[tuple[int, int, int]] = set()

        def admit(search: BlockSearchResult) -> list[BlockObservation]:
            progress.search_complete = search.complete
            observations = []
            for match in search.matches:
                if match.position in seen:
                    continue
                before = self.blocks.observed_block(match.position)
                if before is not None and before.is_air is False:
                    seen.add(match.position)
                    observations.append(before)
            progress.positions += tuple(before.position for before in observations)
            return observations

        try:
            self._check_connection()
            epoch = self.blocks.life_epoch
            search = find_candidates()
            if wait_for_candidates and not search.matches and not search.complete:
                progress.search_complete = False
                # Subscribe before yielding. Coverage and sparse updates can
                # independently reveal the first matching cell at spawn.
                changed = asyncio.Event()
                with ExitStack() as listeners:
                    for subscribe in (bot.subscribe_column_coverage, bot.subscribe_block_changes,
                                      bot.subscribe_dimension_changes, bot.subscribe_session_end):
                        listeners.callback(subscribe(lambda _: changed.set()))
                    wait = timeout
                    if cutoffs.target is not None:
                        left = max(0., cutoffs.target - monotonic())
                        wait = left if wait is None else min(wait, left)
                    async with asyncio.timeout(wait):
                        while not search.matches and not search.complete:
                            await changed.wait()
                            changed.clear()
                            self._check_connection()
                            self.blocks.require_life(epoch)
                            if bot.session_end is not None:
                                raise ConnectionError("session ended while waiting for terrain")
                            search = find_candidates()
            observations = admit(search)
            stop: _CollectionStop = "candidates_exhausted"
            if observations:
                def targets() -> Iterator[tuple[tuple[int, int, int], BlockObservation]]:
                    batch = observations
                    while batch:
                        for before in batch:
                            yield before.position, before
                        if not refresh_candidates:
                            return
                        # The batch loop requests another target only after normal exhaustion.
                        self._check_connection()
                        self.blocks.require_life(epoch)
                        batch = admit(find_candidates())

                stop = await self._run(self._collect_batch(
                    bot, progress, targets(), epoch, ticks=ticks, search_radius=search_radius,
                    timeout=timeout, supply=supply, requested_drop_id=item_id, cutoffs=cutoffs, rules=rules,
                ))
            return progress.snapshot(stop, source_blocks)
        except (Exception, asyncio.CancelledError) as error:
            error.collection_progress = progress.snapshot("interrupted", source_blocks)
            raise
        finally:
            if progress.pickups is not None:
                progress.pickups.close()

    async def collect_mixed_targets(
        self, targets: Iterable[_Target], *, count: int | None = None, ticks: int = 160,
        search_radius: int = 8, timeout: float = 15, rules=None,
    ) -> MixedCollectionBatch:
        if count is not None and (not isinstance(count, int) or count < 0):
            raise ValueError("collection count must be a nonnegative integer")
        distinct = {}
        for target in targets:
            if isinstance(target, EntityState):
                key = (target.runtime_id, target.entity_id)
            else:
                key = target = _cell(target)
            distinct.setdefault(key, target)
        targets = tuple(distinct.values())[:count]
        progress = _MixedProgress(self.blocks.dimension_id, targets)
        try:
            self._check_connection()
            if not targets:
                return progress.snapshot()
            epoch = self.blocks.life_epoch
            selected = {}
            before = {}
            for target in targets:
                if isinstance(target, EntityState):
                    if target.entity_id and (pending := self.entities._bind_drop(target)) is not None:
                        selected[target.runtime_id] = pending
                else:
                    before[target] = self.blocks.observed_block(target)
            entries = ((target, None if isinstance(target, EntityState) else before[target]) for target in targets)
            await self._run(self._collect_batch(
                None, progress, entries, epoch, ticks=ticks, search_radius=search_radius, timeout=timeout,
                selected=selected, rules=rules,
            ))
            return progress.snapshot()
        except (Exception, asyncio.CancelledError) as error:
            error.collection_progress = progress.snapshot()
            raise

    async def _run[T](self, operation: Coroutine[None, None, T], *,
                      before_cleanup: Callable[[], None] | None = None) -> T:
        # A kick can leave the packet reader running while callers wait for the lock.
        async def watch_disconnect():
            self._check_connection()
            packets = self.blocks.packets
            await packets.wait_for_packet(packets.protocol.binding.DisconnectPacket.ID, timeout=None)
            raise ConnectionError("server disconnected while collecting a block")

        watcher = asyncio.create_task(watch_disconnect())
        action = asyncio.create_task(operation)
        try:
            done, _ = await asyncio.wait((watcher, action), return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                await watcher
            self._check_connection()
            return await action
        finally:
            if before_cleanup is not None:
                before_cleanup()
            for task in (action, watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(action, watcher, return_exceptions=True)

    async def _collect_batch(
        self, bot: "Client | None", progress: _BatchProgress,
        targets: Iterable[tuple[_Target, BlockObservation | None]], epoch: int, *,
        ticks: int, search_radius: int, timeout: float, supply: _CollectionSupply = _CollectionSupply(),
        requested_drop_id: int | None = None, cutoffs: _CollectionCutoffs = _CollectionCutoffs(), selected=None, rules=None,
    ) -> _CollectionStop:
        async with self._lock:
            drops = None
            if selected is not None:
                self._check_connection()
                self.blocks.require_life(epoch)
                drops = _SelectedDrops(self.blocks, self.entities, selected, epoch)
            unsubscribe = self.entities.subscribe_entity_lifecycle(drops.observe) if selected else None
            try:
                for target, before in targets:
                    self._check_connection()
                    self.blocks.require_life(epoch)
                    if cutoffs.target_expired():
                        return "work_timeout"
                    progress.pickup_moved = False
                    if isinstance(target, EntityState):
                        result = await self._collect_selected_drop(
                            target, drops, progress, ticks=ticks, search_radius=search_radius, timeout=timeout,
                            rules=rules,
                        )
                    else:
                        result = await _BlockAttempt(
                            self, target, before, progress.dimension_id, ticks=ticks, search_radius=search_radius,
                            timeout=timeout, epoch=epoch, progress=progress, supply=supply,
                            requested_drop_id=requested_drop_id, bot=bot, cutoffs=cutoffs, rules=rules,
                        ).run()
                    if not progress.commit(result):
                        if progress.remaining_count is not None and progress.remaining_count <= 0:
                            return "count_reached"
                        return "target_stopped"
                    if result.status == "target_changed":
                        self.blocks.require_life(epoch)
                return "candidates_exhausted"
            finally:
                if unsubscribe is not None:
                    unsubscribe()

    async def _collect_selected_drop(
        self, target: EntityState, drops: "_SelectedDrops", progress: _MixedProgress, *, ticks: int,
        search_radius: int, timeout: float, rules=None,
    ) -> DropCollection:
        result = drops.result(target)
        if result is not None:
            return result
        pending = drops.selected[target.runtime_id]
        progress.active = DropCollection(target, "pickup_unconfirmed")

        def resolve(runtime_id):
            if runtime_id == target.runtime_id and self.blocks.life_epoch == drops.epoch:
                return pending.live_item
            return None

        attempt = _DropAttempt()
        deadline = asyncio.timeout(timeout)
        receipt = drops.arm(target)
        approach = self.movement._approach_drop(
            self.blocks, self.entities, target, resolve, ticks=ticks, search_radius=search_radius,
            deadline=deadline.when(), on_route=progress.mark_pickup, _pickup=attempt, rules=rules,
        )
        try:
            await attempt.run(approach, receipt, deadline)
        except TimeoutError:
            if not deadline.expired():
                raise
        finally:
            progress.active = drops.result(target) or DropCollection(target, "pickup_unconfirmed")
        self._check_connection()
        self.blocks.require_life(drops.epoch)
        if attempt.release_failure() is not False:
            return replace(progress.active, status="pickup_release_unconfirmed")
        return progress.active
