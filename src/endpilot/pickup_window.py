"""Passive observation of new item actors and the local player's Takes."""

from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ._bot_features import joined
from ._run_scope import current_run_scope
from .entity_state import EntityState, ItemPickup
from .inventory_observation import _InventoryObservation, _pickup_batch_balanced

if TYPE_CHECKING:
    from .client import Client
    from .entities import PendingItemPickup


@dataclass(frozen=True, slots=True)
class ObservedPickup:
    """The first observed appearance and the exact Take of the same item actor."""

    appearance: EntityState
    take: ItemPickup


class PickupWindow(AbstractContextManager):
    """Track one material across a bounded action, including movement and settling.

    Start before the items appear and read before leaving the context. The
    server does not identify what caused a drop or confirm inventory credit
    in its Take packet. With track_inventory=True, read_settled() checks
    the cumulative main inventory gain. Keep unrelated writes to the same
    material out of the interval. Check the source separately.
    """

    def __init__(self, client: Client, item_id: int, *, track_inventory: bool = False):
        if type(item_id) is not int or not item_id:
            raise ValueError("expected a nonzero item ID")
        self._client = client
        self._entities = joined(client._live.entities)
        self._player = client.player_id
        self._item = item_id
        self._epoch = self._entities.actors.dimension_epoch
        self._closed = False
        self._pending: dict[int, PendingItemPickup] = {}
        self._rows: list[ObservedPickup] = []
        self._settled = 0
        self._feedback = None
        self._dirty = False
        visible = self._entities.drops()
        self._runtime_ids = {item.runtime_id for item in visible}
        self._entity_ids = {item.entity_id for item in visible}
        with ExitStack() as stack:
            self._subscriptions = stack
            stack.callback(client.subscribe_entity_lifecycle(self._lifecycle))
            stack.callback(client.subscribe_item_pickups(self._take))
            stack.callback(client.subscribe_dimension_changes(self._end))
            stack.callback(client.subscribe_session_end(self._end))
            if track_inventory:
                client._require_inventory_enabled()
                self._feedback = _InventoryObservation(joined(client._live.inventory), require_all_slots=True)
                stack.callback(client.packets.subscribe_raw(self._observe_balance))
            # Scope cleanup removes the individual listeners. Also end the
            # interval so a retained observer cannot report stale evidence.
            if (scope := current_run_scope()) is not None:
                stack.callback(scope.own(self.close))
            if not self._live():
                raise ConnectionError("pickup observation lost its session")
            self._subscriptions = stack.pop_all()

    def _live(self):
        return (not self._closed and self._client._live.entities is self._entities
                and not self._entities.actors.closed and self._client.session_end is None
                and not self._client.is_changing_dimension
                and self._epoch == self._entities.actors.dimension_epoch)

    def _lifecycle(self, event):
        drop = event.entity
        if self._closed or drop.actor_type != "minecraft:item":
            return
        if event.kind == "left":
            self._pending.pop(drop.runtime_id, None)
            return
        # Take packets identify the item by runtime ID alone. A delayed
        # packet after ID reuse cannot distinguish the two appearances.
        fresh = drop.runtime_id not in self._runtime_ids and drop.entity_id not in self._entity_ids
        self._runtime_ids.add(drop.runtime_id)
        self._entity_ids.add(drop.entity_id)
        self._pending.pop(drop.runtime_id, None)
        if fresh and drop.entity_id and drop.item_network_id == self._item:
            pending = self._entities._bind_drop(drop)
            if pending is not None:
                self._pending[drop.runtime_id] = pending

    def _take(self, take):
        if self._closed:
            return
        pending = self._pending.pop(take.item_runtime_id, None)
        if take.collector_runtime_id != self._player:
            return
        item = take.item
        if item is None or item.item_stack is None:
            self.close()
        elif item.item_stack.item_id == self._item or pending is not None:
            if (pending is None or not pending.current or pending.own_take is not take
                    or take.item_entity_id != pending.item.entity_id
                    or pending.item.item_stack != item.item_stack):
                self.close()
            else:
                self._rows.append(ObservedPickup(pending.item, take))
                self._dirty = True

    def _observe_balance(self, raw):
        if self._closed:
            return
        packets = self._client.packets
        b = packets.protocol.binding
        try:
            if raw.packet_id in (b.InventoryContentPacket.ID, b.InventorySlotPacket.ID,
                                 b.InventoryTransactionPacket.ID, b.packet_id("ItemStackResponsePacket")):
                self._feedback.observe(raw)
                self._dirty = True
            if self._dirty and packets.batch_ending:
                self._dirty = False
                if (len(self._rows) > self._settled and _pickup_batch_balanced(
                        self._item, self._feedback.delta(self._item), (row.take for row in self._rows))):
                    self._settled = len(self._rows)
        except Exception:
            self.close()
            raise

    def read_settled(self) -> tuple[ObservedPickup, ...] | None:
        """Return the last balanced prefix of read(), or None for a lost window."""
        if self._feedback is None:
            raise RuntimeError("read_settled requires track_inventory=True")
        return tuple(self._rows[:self._settled]) if self._live() else None

    def read(self) -> tuple[ObservedPickup, ...] | None:
        """Snapshot matching Takes in order. None means ambiguous or closed."""
        return tuple(self._rows) if self._live() else None

    def _end(self, event):
        self.close()

    def close(self) -> None:
        """Stop observation and discard buffered actor references."""
        if self._closed:
            return
        self._closed = True
        self._subscriptions.close()
        self._pending.clear()
        self._rows.clear()
        self._runtime_ids.clear()
        self._entity_ids.clear()

    def __exit__(self, *exc):
        self.close()
