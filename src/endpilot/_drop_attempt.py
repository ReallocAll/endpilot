"""One actor-bound pickup action and the movement release it owes."""

import asyncio
import math
from dataclasses import dataclass

from .entity_state import EntityState, ItemPickup
from .entities import PendingItemPickup
from .navigation import Cell, NavigationResult


@dataclass(frozen=True, slots=True)
class PickupRouteObservation:
    """One returned ordinary pickup navigation, bound to its observed item actor.

    The last reported plan endpoint is a planning observation, not arrival.
    The navigation result is not evidence of a pickup or inventory gain.
    """

    runtime_id: int
    entity_id: int
    result: NavigationResult
    plan_endpoint: Cell | None = None


@dataclass(frozen=True, slots=True)
class PickupProgress:
    """Evidence at exceptional exit from a bound collect_drop operation.

    Take and input release are independent. Neither proves inventory income.
    A missing progress record means no bound action interval was established.
    """

    target: EntityState
    take: ItemPickup | None
    input_release_unconfirmed: bool | None
    charged_ticks: int
    pickup_routes: tuple[PickupRouteObservation, ...]

    @classmethod
    def from_error(cls, error: BaseException) -> "PickupProgress | None":
        progress = getattr(error, "pickup_progress", None)
        return progress if isinstance(progress, cls) else None


class _DropAttempt:
    def __init__(self):
        self.budget = None
        self._motion: asyncio.Task | None = None

    @property
    def charged_ticks(self):
        return 0 if self.budget is None else self.budget.charged_ticks

    @property
    def phase(self):
        return "idle" if self.budget is None else self.budget.input_phase

    async def run[T](self, approach, receipt: asyncio.Future[T], deadline, *, refused=None) -> T:
        """Race a bound observation against approach, then drain the same input owner."""
        motion = self._motion = asyncio.create_task(approach)
        try:
            async with deadline:
                done, _ = await asyncio.wait((receipt, motion), return_when=asyncio.FIRST_COMPLETED)
                if motion in done:
                    await motion
                    if refused is not None and refused() and not receipt.done():
                        raise RuntimeError("pickup route refused")
                result = await receipt
                # Interrupt a pending direction. A neutral release already
                # underway keeps the rest of the original action interval.
                if not motion.done() and self.phase != "idle":
                    if self.phase == "moving":
                        motion.cancel()
                    await asyncio.wait((motion,))
                return result
        finally:
            receipt.cancel()
            if not motion.done():
                motion.cancel()
                if deadline.when() is not None:
                    left = max(0., deadline.when() - asyncio.get_running_loop().time())
                    await asyncio.wait((motion,), timeout=left)
                    if not motion.done():
                        motion.cancel()
            await asyncio.gather(receipt, motion, return_exceptions=True)

    def release_failure(self, routes=()):
        if any(route.result.input_release_unconfirmed for route in routes):
            return True
        motion = self._motion
        if motion is not None and motion.done() and not motion.cancelled() and motion.exception() is not None:
            return True
        # Task cancellation is not the release result. The movement owner
        # sets this only after release, or when no direction was submitted.
        if self.phase == "idle":
            return False
        return True if self.phase == "draining" else None


async def collect_observed_drop(
    entities, movement, runtime_id: int | EntityState | PendingItemPickup, player_id: int, *,
    ticks: int = 120, timeout: float = 15, blocks=None, route_guard=None, park_timeout: float | None = None, rules=None,
) -> ItemPickup:
    """Approach an observed drop and return only after this player's pickup."""
    if park_timeout is not None and (type(park_timeout) not in (int, float)
                                     or not math.isfinite(park_timeout) or park_timeout <= 0):
        raise ValueError("park timeout must be positive and finite")
    if isinstance(runtime_id, PendingItemPickup):
        pending = runtime_id
        if pending._owner is not entities or pending.collector_runtime_id != player_id:
            raise ValueError("pending pickup does not belong to the current player")
        drop = pending.live_item
    else:
        snapshot = runtime_id if isinstance(runtime_id, EntityState) else entities.get(runtime_id)
        pending = entities._bind_drop(snapshot) if snapshot is not None else None
        drop = None if pending is None else pending.live_item
    if pending is None or drop is None or pending.collector_runtime_id != player_id:
        raise ValueError("item actor is not currently observed")
    runtime_id = drop.runtime_id
    deadline = asyncio.timeout(timeout)
    routes = []
    refused = False

    def shorten_parked_wait():
        limit = asyncio.get_running_loop().time() + park_timeout
        if not deadline.expired() and (deadline.when() is None or limit < deadline.when()):
            deadline.reschedule(limit)

    def allowed(route):
        nonlocal refused
        refused = refused or route_guard(route) is not True
        return not refused

    def record(result, endpoint):
        routes.append(PickupRouteObservation(runtime_id, drop.entity_id, result, endpoint))

    attempt = _DropAttempt()

    def resolve(selected):
        return pending.live_item if selected == runtime_id else None

    try:
        if blocks is None and (route_guard is not None or rules is not None):
            raise RuntimeError("guarded pickup requires terrain observations")
        pickup = pending._next_own_take()
        if blocks is None:
            approach = movement.follow_entity(
                entities, runtime_id, ticks=ticks, stop_distance=0.0, _resolve=resolve, _pickup=attempt,
            )
        else:
            approach = movement._approach_drop(
                blocks, entities, drop, resolve, ticks=ticks, deadline=deadline.when(),
                rules=rules, route_guard=allowed if route_guard is not None else None,
                on_route_result=record, _pickup=attempt,
                on_parked=shorten_parked_wait if park_timeout is not None else None,
            )
        receipt = await attempt.run(approach, pickup, deadline, refused=lambda: refused)
        entities._require_live()
        if not pending.current:
            raise RuntimeError("world changed while releasing pickup input")
        if attempt.release_failure(routes) is not False:
            raise RuntimeError("pickup input release unconfirmed")
        return receipt
    except (Exception, asyncio.CancelledError) as error:
        error.pickup_progress = PickupProgress(drop, pending.own_take, attempt.release_failure(routes), attempt.charged_ticks, tuple(routes))
        raise
