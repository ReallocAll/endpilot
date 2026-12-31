"""Correlate observed Takes with main inventory changes."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .entity_state import ItemPickup

if TYPE_CHECKING:
    from .client import Client


@dataclass(frozen=True, slots=True)
class PickupGain:
    """One adjacent pickup and matching gain, in inventory order."""

    take: ItemPickup
    before: int
    after: int


class PickupInventory(AbstractContextManager):
    """Observe one material on a joined connection until closed or the dimension changes.

    Start before the first event. Supply the original pickup objects to read().
    The buffer holds at most two observations per pending gain. It never drops
    an older observation to make a later gain appear attributable. Keep
    unrelated same-item writes out of this interval. The server supplies
    no joint transaction ID for a pickup and its inventory update.
    """

    def __init__(self, client: Client, item_id: int, *, max_pending: int = 1,
                 on_change: Callable[[ItemPickup | None], None] | None = None,
                 on_close: Callable[[], None] | None = None):
        if type(item_id) is not int or not item_id:
            raise ValueError("expected a nonzero item ID")
        self._rows: list[ItemPickup | tuple[int, int]] = []
        self.max_pending = max_pending
        self._client = client
        self._connection = client.packets
        self._player = client.player_id
        self._item = item_id
        self._change = on_change
        self._ended = on_close
        self._count = client.inventory_count(item_id)
        self._epoch = client.inventory_observation_epoch
        self._invalid = self._epoch is None
        self._closed = False
        with ExitStack() as stack:
            self._subscriptions = stack
            stack.callback(client.subscribe_item_pickups(self._take))
            stack.callback(client.subscribe_inventory_changes(self._inventory))
            stack.callback(client.subscribe_dimension_changes(self._end))
            stack.callback(client.subscribe_session_end(self._end))
            if not self._live():
                raise ConnectionError("pickup observation lost its session")
            self._subscriptions = stack.pop_all()

    @property
    def max_pending(self) -> int:
        return self._capacity

    @max_pending.setter
    def max_pending(self, value: int):
        if type(value) is not int or value < 1:
            raise ValueError("max_pending must be a positive integer")
        if len(self._rows) > value * 2:
            raise ValueError("cannot discard pending observations")
        self._capacity = value

    def _live(self):
        if self._closed:
            return False
        try:
            if (self._client.session_end is None and self._client.packets is self._connection
                    and not self._client.is_changing_dimension):
                if self._client.inventory_observation_epoch != self._epoch:
                    self.invalidate()
                return True
        except (ConnectionError, RuntimeError):
            pass
        self._end(None)
        return False

    def _end(self, event):
        if not self._closed:
            self.close()
            if self._ended is not None:
                self._ended()

    def close(self) -> None:
        """Release subscriptions. Only automatic closure invokes on_close."""
        self._closed = True
        self._rows.clear()
        self._subscriptions.close()

    def __exit__(self, *exc):
        self.close()

    @property
    def invalid(self) -> bool:
        return not self._live() or self._invalid

    @property
    def empty(self) -> bool:
        return not self.invalid and not self._rows

    def invalidate(self) -> None:
        """Discard ambiguous evidence without opening a new observation interval."""
        self._invalid = True
        self._rows.clear()

    def _append(self, row):
        # Two gains or two Takes at the start of a pair can no longer
        # be matched by arrival order, even if totals eventually agree.
        if (len(self._rows) >= self.max_pending * 2
                or len(self._rows) % 2 and type(row) is type(self._rows[-1])):
            self.invalidate()
        elif not self._invalid:
            self._rows.append(row)
        if self._change is not None:
            self._change(row if isinstance(row, ItemPickup) else None)

    def _inventory(self, change):
        if not self._live():
            return
        if change.before is None or change.after is None:
            self.invalidate()
            return
        before = self._count
        self._count = self._client.inventory_count(self._item)
        if before != self._count:
            self._append((before, self._count))

    def _take(self, take):
        if not self._live():
            return
        if take.collector_runtime_id != self._player:
            return
        if take.item is None or take.item.item_stack is None:
            self.invalidate()
        elif take.item.item_stack.item_id == self._item:
            self._append(take)

    def read(self, expected: Iterable[ItemPickup], *, required: ItemPickup | None = None,
             interval: tuple[int, int] | None = None, allow_stacks: bool = False) -> tuple[PickupGain, ...] | None:
        """Consume a matching prefix or require one complete inventory interval.

        With allow_stacks, a single Take may explain its exact stack size.
        Both arguments together require the exact Take and all changes from
        before through after. None consumes nothing. An empty tuple means
        there is no eligible prefix yet.
        """
        if type(allow_stacks) is not bool:
            raise TypeError("allow_stacks must be a bool")
        if (required is None) != (interval is None):
            raise ValueError("supply required and interval together")
        if interval is not None and (len(interval) != 2 or any(type(n) is not int or n < 0 for n in interval)):
            raise ValueError("expected nonnegative before and after counts")
        allowed = {id(event): event for event in expected}
        if self.invalid or self._client.inventory_count(self._item) != self._count:
            return None
        before = None if interval is None else interval[0]
        gains = []
        used = set()
        for offset in range(0, len(self._rows) - 1, 2):
            take, delta = self._rows[offset:offset + 2]
            if isinstance(delta, ItemPickup):
                take, delta = delta, take
            if (not isinstance(take, ItemPickup) or not isinstance(delta, tuple)
                    or not take.item.item_count or take.item.item_count < 1
                    or not allow_stacks and take.item.item_count != 1
                    or allowed.get(id(take)) is not take
                    or take.item._appearance in used):
                break
            start, end = delta
            if end != start + take.item.item_count or (before is not None and start != before):
                break
            gains.append(PickupGain(take, start, end))
            used.add(take.item._appearance)
            before = end
        if interval is not None and (len(gains) * 2 != len(self._rows) or before != interval[1]
                                     or self._count != before or not any(g.take is required for g in gains)):
            return None
        del self._rows[:2 * len(gains)]
        return tuple(gains)
