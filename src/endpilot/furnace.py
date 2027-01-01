"""Exact input, fuel and output transfers for an already open furnace."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from .interaction import InteractionDeadline, OwnedWindow

if TYPE_CHECKING:
    from .client import Client
    from .containers import ContainerWindow


_FURNACE_SLOTS = (0, 1, 2)


class FurnaceBatchError(RuntimeError):
    """A furnace batch stopped. Earlier transfers may have already settled."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _stack_id(item):
    try:
        return None if item is None else int(item.id)
    except (AttributeError, TypeError, ValueError):
        return None


def _empty_slot(bot):
    empty = []
    for raw_slot, item in bot.inventory_slots.items():
        try:
            slot = int(raw_slot)
        except (TypeError, ValueError):
            continue
        if 0 <= slot < 36 and item is not None and _stack_id(item) == 0:
            empty.append(slot)
    return min(empty, default=None)


def _stack_count(item):
    if item is None:
        return None
    try:
        return int(item.stack_size)
    except (AttributeError, TypeError, ValueError):
        return None


def _find_slot(slots, item_id, minimum, *, prefer_exact):
    fallback = None
    for slot in range(36):
        item = slots.get(slot)
        if _stack_id(item) != item_id or (count := _stack_count(item)) is None or count < minimum:
            continue
        if not prefer_exact or count == minimum:
            return slot
        if fallback is None:
            fallback = slot
    return fallback


def _verdict(reply):
    return getattr(getattr(reply, "result", None), "name", None)


async def smelt_furnace_batch(
    bot: Client,
    window: ContainerWindow,
    *,
    raw_id: int,
    fuel_id: int,
    cooked_id: int,
    amount: int,
    fuel_amount: int,
    deadline: float,
    cook_timeout_s: float = 30.0,
    continue_if: Callable[[], bool] | None = None,
    on_event: Callable[[str, object], None] | None = None,
):
    """Smelt and take an exact batch from the caller's open empty furnace.

    The deadline uses time.monotonic(). The optional synchronous callback
    receives observations and native replies as they occur. A completed
    batch returns the take reply. The caller owns the window and its close.
    """
    if type(amount) is not int or amount <= 0 or type(fuel_amount) is not int or fuel_amount <= 0:
        raise ValueError("batch amounts must be positive integers")
    if window is None or getattr(window, "container_type", None) != "FURNACE":
        raise ValueError("expected an already open furnace window")

    budget = InteractionDeadline(deadline, FurnaceBatchError, bot, continue_if=continue_if)
    owner = OwnedWindow(budget.session, window, FurnaceBatchError)

    def emit(event, value):
        if on_event is not None:
            on_event(event, value)

    async def transfer(call, phase, source, destination, count):
        owner.require_current()
        try:
            timeout = budget.remaining()
            emit("transfers_started", True)
            owner.require_current()
            reply = await call(source, destination, amount=count, timeout=timeout)
        except FurnaceBatchError:
            raise
        except Exception as exc:
            raise FurnaceBatchError(f"{phase}_failed", f"{type(exc).__name__}: {exc}") from exc
        # Publish the reply even if its window disappeared during the request.
        emit(phase, reply)
        owner.require_current()
        if (verdict := _verdict(reply)) != "SUCCESS":
            raise FurnaceBatchError(f"{phase}_failed", f"{phase} returned {verdict}")
        return reply

    owner.require_current()
    try:
        slots = await bot.wait_for_container_slots(timeout=budget.remaining())
    except FurnaceBatchError:
        raise
    except Exception as exc:
        raise FurnaceBatchError("slots_unavailable", f"{type(exc).__name__}: {exc}") from exc
    owner.require_current()
    if not isinstance(slots, dict) or any(slot not in slots or _stack_id(slots[slot]) is None
                                          for slot in _FURNACE_SLOTS):
        raise FurnaceBatchError("slots_unavailable", "furnace slots 0, 1 and 2 were not observed")
    initial = {slot: _stack_id(slots[slot]) for slot in _FURNACE_SLOTS}
    emit("initial_slots", initial.copy())
    if any(initial.values()):
        raise FurnaceBatchError("furnace_not_empty", f"initial furnace slots {initial}")

    inventory = bot.inventory_slots
    needs_space = _empty_slot(bot) is None
    raw_slot = _find_slot(inventory, raw_id, amount, prefer_exact=needs_space)
    fuel_slot = _find_slot(inventory, fuel_id, fuel_amount, prefer_exact=needs_space)
    emit("sources", {"raw": raw_slot, "fuel": fuel_slot})
    if raw_slot is None or fuel_slot is None:
        raise FurnaceBatchError("source_missing", f"raw source {raw_slot}, fuel source {fuel_slot}")

    emit("transfers_started", False)
    if (needs_space and _stack_count(inventory[raw_slot]) != amount
            and _stack_count(inventory[fuel_slot]) != fuel_amount):
        raise FurnaceBatchError("no_empty_slot", "neither transfer would free a result slot")

    await transfer(bot.put_into_container, "put_raw", raw_slot, 0, amount)
    fuel = bot.inventory_slots.get(fuel_slot)
    if _stack_id(fuel) != fuel_id or (_stack_count(fuel) or 0) < fuel_amount:
        raise FurnaceBatchError("source_missing", "fuel source changed after raw transfer")
    await transfer(bot.put_into_container, "put_fuel", fuel_slot, 1, fuel_amount)
    destination = _empty_slot(bot)
    emit("destination", destination)
    if destination is None:
        raise FurnaceBatchError("no_empty_slot", "no empty main inventory slot")

    cook_deadline = min(deadline, time.monotonic() + cook_timeout_s)
    while (left := cook_deadline - time.monotonic()) > 0:
        try:
            output = await bot.wait_for_container_item(2, cooked_id, count=amount,
                                                       timeout=min(1.0, left))
        except TimeoutError:
            output = None
        except RuntimeError:
            owner.require_current()
            raise
        owner.require_current()
        if output is not None:
            # Preserve the observation even if the next guard stops the batch.
            # Only a separate transfer verdict can confirm collection.
            emit("result_slot", {"slot": 2, "id": output.id, "count": output.stack_size})
        budget.remaining()
        try:
            progress = bot.furnace_progress
        except Exception:
            progress = None
        slots = bot.container_slots
        item = slots.get(2) if isinstance(slots, dict) else None
        result_id, result_count = _stack_id(item), _stack_count(item)
        emit("sample", {
            "cook": getattr(progress, "cook_ticks", None),
            "burn": getattr(progress, "burn_remaining_ticks", None),
            "burn_total": getattr(progress, "burn_total_ticks", None),
            "result_id": result_id,
            "result_count": result_count,
        })
        if output is not None and result_id == cooked_id and (result_count or 0) >= amount:
            break
    else:
        raise FurnaceBatchError("cook_timeout", "expected cooked result did not appear")
    # The destination and output are current, not cached before cooking.
    destination = _empty_slot(bot)
    emit("destination", destination)
    if destination is None:
        raise FurnaceBatchError("no_empty_slot", "no empty main inventory slot at take")
    return await transfer(bot.take_from_container, "take", 2, destination, amount)
