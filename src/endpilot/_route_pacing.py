"""Frame cadence for one route, whether direct, segmented or braking."""

import asyncio
from time import perf_counter_ns

from .client_clock import TICK_PERIOD_NS, _next_input_slot, _skip_expired_input_slots


async def wait_walk_slot(slot_ns: int) -> int:
    while True:
        now_ns = perf_counter_ns()
        slot_ns = _skip_expired_input_slots(slot_ns, now_ns)
        delay_ns = slot_ns - now_ns
        if delay_ns <= 0:
            return slot_ns
        await asyncio.sleep(delay_ns / 1e9)


class WalkPacing:
    __slots__ = ("_slot_ns", "_completed_ns")

    def __init__(self) -> None:
        self._slot_ns: int | None = None
        self._completed_ns = 0

    @property
    def active(self) -> bool:
        return self._slot_ns is not None

    def slot(self) -> int:
        return perf_counter_ns() if self._slot_ns is None else self._slot_ns

    def reset(self) -> None:
        self._slot_ns = None

    def book_next(self, submitted_slot_ns: int) -> None:
        self._completed_ns = perf_counter_ns()
        self._slot_ns = _next_input_slot(submitted_slot_ns, self._completed_ns)

    def has_slack(self, slice_ns: int) -> bool:
        # Leave another slice for the last expansion and input preparation.
        return self._slot_ns is not None and self._slot_ns - perf_counter_ns() > 2 * slice_ns

    async def await_next(self) -> None:
        if self._slot_ns is not None:
            self._slot_ns = await wait_walk_slot(self._slot_ns)

    async def finish(self) -> bool:
        if self._slot_ns is None:
            return False
        finish_ns = max(self._slot_ns, self._completed_ns + TICK_PERIOD_NS)
        self.reset()
        delay_ns = finish_ns - perf_counter_ns()
        if delay_ns <= 0:
            return False
        await asyncio.sleep(delay_ns / 1e9)
        return True
