"""Attribution of block and item effects from server observations."""

import asyncio
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace

from ._drop_attempt import _DropAttempt, PickupRouteObservation
from .blocks import BlockObservation, Blocks, BlockUpdate
from .collection_storage import CollectionStorageResult
from .entities import DropEvidence, Entities, PendingItemPickup
from .entity_state import EntityState, ItemPickup
from .harvest import HarvestTool, HarvestToolAcquisition, HarvestToolChest
from .inventory_observation import _InventoryObservation
from .movement import BlockApproach
from .navigation import NavigationResult

_KELP = "minecraft:kelp"


@dataclass(frozen=True, slots=True)
class BlockCollection:
    """Evidence received during one collection attempt.

    Drops are new item actors first reported inside the target block. Their
    source may be indistinguishable on this stream. In counted collection,
    the collector and inventory delta normally refer to the requested item.
    After timeout, they may describe a confirmed pickup of another item
    instead. confirmed_pickups contains only attributable OwnTake and
    inventory pairs, independent of timeout, storage and release status.
    pickup_drop identifies a sole confirmed actor when available.
    An unknown delta is None. Ordered refills record each chest and its available
    acquisition evidence in tool_refill_attempts. An opted-in storage trip
    records its last transfer and stopping reason in storage_attempt. A
    multi-chest trip also records each attempted chest in storage_attempts.
    mining_release_unconfirmed means a mining release may or may not have
    been sent in this session; confirmed block and pickup evidence still stands.
    drop_origin_route records an optional step toward the newly cleared cell.
    It does not identify an item actor or prove pickup.
    pickup_routes records only returned ordinary drop-follow navigation attempts;
    an empty tuple does not distinguish no route from an interrupted attempt.
    """

    position: tuple[int, int, int]
    status: str
    block_before: BlockObservation | None
    block_after: BlockObservation | None = None
    drops: tuple[EntityState, ...] = ()
    collector_id: int | None = None
    inventory_delta: int | None = None
    timed_out: bool = False
    approach: BlockApproach | None = None
    tool: HarvestTool | None = None
    tool_acquisition: HarvestToolAcquisition | None = field(default=None, kw_only=True)
    tool_refill_attempts: tuple[tuple[HarvestToolChest, HarvestToolAcquisition | None], ...] = field(
        default=(), kw_only=True,
    )
    storage_attempt: CollectionStorageResult | None = field(default=None, kw_only=True)
    storage_attempts: tuple[tuple[tuple[int, int, int], CollectionStorageResult], ...] = field(
        default=(), kw_only=True,
    )
    confirmed_takes: tuple[ItemPickup, ...] = field(default=(), kw_only=True)
    drop_origin_route: NavigationResult | None = field(default=None, kw_only=True, compare=False)
    pickup_routes: tuple[PickupRouteObservation, ...] = field(default=(), kw_only=True, compare=False)
    pending_pickup: PendingItemPickup | None = field(default=None, kw_only=True, repr=False, compare=False)
    mining_release_unconfirmed: bool = field(default=False, kw_only=True)
    # None includes a pre-wire handoff whose send did not return.
    mining_start_submitted: bool | None = field(default=None, kw_only=True)
    input_release_unconfirmed: bool | None = field(default=None, kw_only=True)

    @property
    def confirmed_pickups(self) -> tuple[EntityState, ...]:
        return tuple(take.item for take in self.confirmed_takes)

    @property
    def pickup_confirmed(self) -> bool:
        return bool(self.confirmed_takes)

    @property
    def release_unconfirmed(self) -> bool:
        """Either release is still outstanding or its outcome is unknown."""
        return self.input_release_unconfirmed is not False or self.mining_release_unconfirmed is not False

    @property
    def effect_unconfirmed(self) -> bool:
        """A possible break or inventory change still needs reconciliation.

        Release obligations are separate. A known drop awaiting pickup does
        not by itself imply that an inventory change took place.
        """
        if self.mining_start_submitted is not False and self.block_after is None:
            return True
        if self.status == "inventory_unconfirmed":
            return True
        attempts = (
            self.tool_acquisition, self.storage_attempt,
            *(attempt for _, attempt in self.tool_refill_attempts),
            *(attempt for _, attempt in self.storage_attempts),
        )
        return any(
            attempt.transfer.effect_unconfirmed
            for attempt in attempts if attempt is not None and attempt.transfer is not None
        )

    @property
    def pickup_drop(self) -> EntityState | None:
        return self.confirmed_takes[0].item if len(self.confirmed_takes) == 1 else None

    def confirmed_item_count(self, item_id: int, *, item_name: str | None = None) -> int:
        """Count attributable native pickups independently of the final action status."""
        return sum(drop.item_count for drop in self.confirmed_pickups
                   if drop.item_network_id == item_id and (item_name is None or drop.item_id == item_name))


@dataclass(frozen=True, slots=True)
class DropCollection:
    """Outcome for one selected item actor, with its matching server pickup if observed.

    pickup_release_unconfirmed retains a matched Take when an owned cleanup
    outlives the per-target timeout. The batch does not start another target.
    """

    target: EntityState
    status: str
    pickup: ItemPickup | None = None


class _SelectedDrops:
    """Observe replacement during a batch even if the replacement later vanishes."""

    def __init__(self, blocks, entities, selected, epoch):
        self.blocks, self.entities, self.selected, self.epoch = blocks, entities, selected, epoch
        self.by_id = {pending.item.entity_id: pending for pending in selected.values()}
        self.replaced = set()
        self.waiting = None

    def arm(self, target):
        future = asyncio.get_running_loop().create_future()
        self.waiting = target, future
        return future

    def observe(self, event) -> None:
        if (self.blocks.life_epoch == self.epoch and event.reason != "dimension_changed"
                and (event.kind == "entered" or event.reason == "replaced")):
            entity = event.entity
            for pending in (self.selected.get(entity.runtime_id), self.by_id.get(entity.entity_id)):
                if pending is not None and pending.live_item is None:
                    self.replaced.add(pending.item.runtime_id)
        if self.waiting is not None:
            target, future = self.waiting
            if not future.done() and (result := self.result(target)) is not None:
                future.set_result(result)

    def result(self, target: EntityState) -> DropCollection | None:
        pending = self.selected.get(target.runtime_id)
        if pending is None or not pending.item.same_actor(target):
            return DropCollection(target, "target_unobserved")
        if (pickup := pending.take) is not None:
            status = "picked_up" if pending.own_take is pickup else "picked_up_by_other"
            return DropCollection(pending.item, status, pickup)
        if target.runtime_id in self.replaced:
            return DropCollection(target, "target_changed")
        if self.blocks.life_epoch != self.epoch:
            return DropCollection(target, "pickup_unconfirmed")
        if pending.live_item is None:
            replacement = self.entities.get(target.runtime_id) or self.entities.actors.get_by_unique_id(target.entity_id)
            return DropCollection(target, "target_changed" if replacement is not None else "pickup_unconfirmed")
        return None


class _CollectionObservation:
    def __init__(
        self, blocks: Blocks, entities: Entities, base: BlockCollection, epoch: int, *,
        requested_drop_id: int | None = None, remaining_count: int | None = None, kelp: bool = False,
        allow_other_item_at_timeout: bool = True,
    ):
        self.blocks = blocks
        self.inventory = blocks.inventory
        self.base = base
        self.before = base.block_before
        self.epoch = epoch
        self.dimension = blocks.dimension_id
        self.kelp = kelp
        self.end_packet: int | None = None
        self.after = None
        self.started = False
        self.start_submitted = False
        # Retain the current motion owner's evidence through cancellation cleanup.
        self.follow: _DropAttempt | None = None
        self.inventory_feedback: _InventoryObservation | None = None
        self.items = DropEvidence(entities)
        self.drop_origin_route: NavigationResult | None = None
        self.pickup_routes: list[PickupRouteObservation] = []
        self.requested_drop_id = requested_drop_id
        self.allow_other_item_at_timeout = allow_other_item_at_timeout
        self.remaining_count = remaining_count
        # Includes unrelated matching takes needed to balance inventory.
        # Only identities from the original break receive collection credit.
        self.accounted_pickups = {}
        self.storage_item_id: int | None = None
        self.storage_attempt: CollectionStorageResult | None = None
        self.storage_attempts: dict[tuple[int, int, int], CollectionStorageResult] = {}
        self.storage_write_seen = False
        self.batch_pending = False
        self.changed = asyncio.Event()
        b = blocks.packets.protocol.binding
        self.watched = {
            b.InventoryContentPacket.ID, b.InventorySlotPacket.ID,
            b.InventoryTransactionPacket.ID, b.DisconnectPacket.ID, b.ChangeDimensionPacket.ID,
            b.RespawnPacket.ID, b.RemoveActorPacket.ID, b.ItemStackResponsePacket.ID,
        }

    def receive(self, raw):
        ended = False
        if raw.packet_id in self.watched:
            self.batch_pending = True
            ended = self.observe(raw)
        if ended or self.blocks.packets.batch_ending:
            self.finish_batch()
        return ended

    def start(self):
        self.inventory_feedback = _InventoryObservation(self.inventory)
        self.items.exclude_visible()
        self.started = True

    def begin_storage(self, item_id):
        # The original drop still exists at this boundary. Earlier gains
        # cannot be its income.
        self.storage_item_id = item_id
        self.inventory_feedback = _InventoryObservation(self.inventory, require_all_slots=True)

    def record_storage(self, chest, attempt):
        self.storage_attempt = attempt
        if chest is not None:
            self.storage_attempts[chest] = attempt
        self.settle()

    def accept_kelp_update(self, update: BlockUpdate) -> bool:
        # The mining waiter supplies a directly received update for the held cell and primary layer.
        if not self.started or self.blocks.life_epoch != self.epoch or self.blocks.dimension_id != self.dimension:
            return False
        current = self.blocks.ordinary_block_state(update.position)
        if (current is None or current.runtime_id != update.runtime_id or current.name != "minecraft:water"
                or current.properties != {"liquid_depth": 0}):
            return False
        self.after = self.blocks.observed_block(update.position)
        return True

    def applied(self, updates):
        if (not self.started or self.blocks.life_epoch != self.epoch or self.end_packet is not None
                or not any(update.position == self.before.position for update in updates)):
            return
        self.batch_pending = True
        if self.after is None and not self.kelp:
            current = self.blocks.observed_block(self.before.position)
            if current is not None and current.is_air is True:
                self.after = current

    def observe(self, raw) -> bool:
        protocol = self.blocks.packets.protocol
        b = protocol.binding
        packet_id = raw.packet_id
        # The session's block, entity and inventory callbacks run before this one.
        if (packet_id in (b.DisconnectPacket.ID, b.ChangeDimensionPacket.ID)
                or self.blocks.life_epoch != self.epoch):
            self.end_packet = packet_id
            return True
        if packet_id == b.RespawnPacket.ID:
            return False
        if not self.started:
            return False
        if packet_id != b.RemoveActorPacket.ID and self.inventory_feedback is not None:
            self.inventory_feedback.observe(raw)
        return False

    def finish_batch(self) -> None:
        if self.batch_pending:
            self.batch_pending = False
            self.settle()
            self.changed.set()

    @contextmanager
    def watch(self):
        # Actor evidence is projected once by Entities. The packet reader
        # still owns the boundary at which inventory and Takes can balance.
        with ExitStack() as subscriptions:
            self.items.observe(subscriptions, self._accept_drop, self._tracking_items)
            subscriptions.callback(self.blocks._subscribe_primary(self.applied))
            watcher = self.blocks.packets._expect_raw(self.receive)
            subscriptions.callback(watcher.cancel)
            yield watcher

    def _tracking_items(self) -> bool:
        if not self.started or self.end_packet is not None:
            return False
        self.batch_pending = True
        return True

    def _accept_drop(self, drop: EntityState) -> bool:
        return (all(corner <= value < corner + 1 for corner, value in zip(self.before.position, drop.position))
                and (self.requested_drop_id is not None or bool(drop.item_network_id and drop.item_count)))

    @property
    def confirmed_count(self):
        return sum(take.item.item_count for take in self._confirmed_takes())

    def pickup_candidates(self) -> tuple[EntityState, ...]:
        if self.kelp:
            return tuple(drop for drop in self.items.drops
                         if drop.item_id == _KELP and drop.item_network_id and (drop.item_count or 0) > 0)
        requested = self.requested_drop_id
        if requested is None:
            return self.items.drops
        candidates = tuple(drop for drop in self.items.drops if drop.item_network_id in (requested, None, 0))
        # Without an observed requested item, there is no candidate to pursue.
        return candidates if any(drop.item_network_id == requested for drop in candidates) else ()

    def live_drop(self, drop: EntityState) -> EntityState | None:
        identity = drop._drop_key
        pending = self.items.candidates.get(identity)
        if (self.blocks.life_epoch != self.epoch or not drop.entity_id
                or pending is None or pending.item is not drop or not drop.item_network_id or not drop.item_count
                or (self.kelp and drop.item_id != _KELP)
                or (self.requested_drop_id is not None and drop.item_network_id != self.requested_drop_id)
                or identity in self.items.takes
                or (self.remaining_count is not None and self.confirmed_count >= self.remaining_count)
                or (self.storage_attempt is not None and len(self.pickup_candidates()) != 1)):
            return None
        return pending.live_item

    def _pickup_delta(self, item_id: int) -> int | None:
        delta = self.inventory_feedback.delta(item_id)
        if delta is None or not self.storage_write_seen or item_id != self.storage_item_id:
            return delta
        transfer = None if self.storage_attempt is None else self.storage_attempt.transfer
        if transfer is None or any(step.confirmed is None for step in transfer.steps):
            return None
        return delta + transfer.confirmed_count

    def _confirmed_takes(self):
        return (take for key, take in self.accounted_pickups.items() if key in self.items.candidates)

    def _unsettled(self, item_id):
        player = self.inventory.player_id
        pending = {}
        for identity, take in self.items.takes.items():
            if identity in self.accounted_pickups or player != take.collector_runtime_id:
                continue
            drop = take.item
            if identity is None or drop is None or not drop.item_network_id:
                return None
            if drop.item_network_id == item_id:
                if not drop.item_count:
                    return None
                pending[identity] = take
        return pending

    def _selection(self, timed_out):
        candidates = self.pickup_candidates()
        if (timed_out and self.allow_other_item_at_timeout and self.requested_drop_id is not None
                and not candidates and len(self.items.candidates) == 1 and self.items.drops[0].item_network_id):
            return self.items.drops, True
        return candidates, False

    def settle(self, *, timed_out=False):
        """Commit balanced Takes only at a complete packet or storage boundary."""
        if self.batch_pending or self.after is None or not self.items.takes:
            return
        candidates, _ = self._selection(timed_out)
        item_ids = {drop.item_network_id for drop in candidates if drop.item_network_id and drop.item_count}
        if len(item_ids) != 1:
            return
        item_id, = item_ids
        pending = self._unsettled(item_id)
        if (pending and any(drop._drop_key in pending for drop in candidates)
                and self._pickup_delta(item_id) == sum(
                    take.item.item_count for group in (self.accounted_pickups, pending) for take in group.values()
                    if take.item.item_network_id == item_id)):
            self.accounted_pickups.update(pending)

    def result(
        self, *, timed_out: bool = False, dimension_changed: bool = False,
    ) -> BlockCollection:
        drops = self.items.drops
        collector_id = None
        delta = None
        status = "break_unconfirmed"
        if self.after is not None:
            status = "drop_unobserved"
            candidates, other_item_at_timeout = self._selection(timed_out)
            item_ids = {drop.item_network_id for drop in candidates if drop.item_network_id and drop.item_count}
            if len(item_ids) > 1:
                status = "ambiguous_drop"
            elif item_ids:
                item_id, = item_ids
                delta = self._pickup_delta(item_id)
                known = {drop._drop_key: drop for drop in candidates
                         if drop.item_network_id == item_id and drop.item_count}
                ending = timed_out or dimension_changed
                pending = self._unsettled(item_id)
                unambiguous = pending is not None and (not ending or pending.keys() <= known.keys())
                unconfirmed = {identity: drop for identity, drop in known.items()
                               if identity not in self.accounted_pickups}
                player_id = self.inventory.player_id
                opponent = set()
                own_pending = False
                for identity in unconfirmed:
                    if (take := self.items.takes.get(identity)) is not None:
                        if take.collector_runtime_id == player_id:
                            own_pending = True
                        else:
                            opponent.add(take.collector_runtime_id)
                received = known.keys() & self.accounted_pickups.keys()
                if received:
                    collector_id = player_id
                    delta = self.confirmed_count
                elif own_pending:
                    collector_id = player_id
                elif len(opponent) == 1:
                    collector_id, = opponent
                if ((not unambiguous and collector_id == player_id)
                        or (ending and (len(known) != len(candidates) or known.keys() & self.items.uncertain))):
                    status = "ambiguous_drop"
                elif ((not unconfirmed and len(known) == len(candidates))
                      or (received and self.remaining_count is not None and delta >= self.remaining_count)):
                    status = "collected"
                elif opponent and not own_pending and all(identity in self.items.takes for identity in unconfirmed):
                    status = "taken_by_other"
                    if self.remaining_count is not None and (
                            pending != {} or len(known) != len(candidates) or known.keys() & self.items.uncertain):
                        status = "ambiguous_drop"
                elif (collector_id == player_id
                      and not any(self.live_drop(drop) is not None for drop in unconfirmed.values())):
                    status = "inventory_unconfirmed"
                else:
                    status = "pickup_unconfirmed"
            if other_item_at_timeout and status != "collected":
                status, collector_id, delta = "drop_unobserved", None, None
        # Keep the exact Take snapshot. A moving actor can have many snapshots
        # and its wire IDs may already have been reassigned by the next packet.
        confirmed = tuple(self._confirmed_takes())
        attempt = self.storage_attempt
        storage_attempts = tuple(self.storage_attempts.items())
        if attempt is not None and attempt.stop_reason != "complete":
            status = "storage_incomplete" if confirmed else "pickup_unconfirmed"
            if timed_out and attempt.stop_reason == "cancelled":
                attempt = replace(attempt, stop_reason="timeout")
                if storage_attempts:
                    storage_attempts = (*storage_attempts[:-1], (storage_attempts[-1][0], attempt))
        pending = None
        if (status=="pickup_unconfirmed" and timed_out and not dimension_changed
                and len(drops)==1 and collector_id is None and self.live_drop(drops[0]) is not None
                and (self.remaining_count is None or self._unsettled(self.requested_drop_id) == {})):
            pending = self.items.candidates[drops[0]._drop_key]
        return replace(
            self.base,
            mining_start_submitted=True if self.start_submitted else None if self.started else False,
            input_release_unconfirmed=(None if self.follow is not None and self.follow.phase != "idle" else False),
            status="dimension_changed" if dimension_changed else status,
            block_after=self.after,
            drops=drops,
            collector_id=collector_id,
            inventory_delta=delta,
            timed_out=timed_out,
            storage_attempt=attempt or self.base.storage_attempt,
            storage_attempts=self.base.storage_attempts + storage_attempts,
            confirmed_takes=confirmed,
            drop_origin_route=self.drop_origin_route,
            pickup_routes=tuple(self.pickup_routes),
            pending_pickup=pending,
        )
