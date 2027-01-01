"""Observed personal-inventory quick moves into the hotbar."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .interaction import InteractionDeadline, OwnedWindow

if TYPE_CHECKING:
    from .client import Client


def _item_id(item):
    try:
        return None if item is None else int(item.id)
    except (AttributeError, TypeError, ValueError):
        return None


async def ensure_hotbar(bot: Client, item_id: int | None, deadline: float) -> tuple[int | None, str | None]:
    """Find an observed item in the hotbar or quick-move its observed main stack.

    The deadline uses time.monotonic(). A successful move requires a confirmed
    destination that still contains the item after closing the owned inventory
    screen. This operation does not select the hotbar slot.
    """
    if item_id is None:
        return None, None
    source = min((slot for slot, item in bot.inventory_slots.items()
                  if _item_id(item) == item_id), default=None)
    if source is None or source < 9:
        return source, None

    budget = InteractionDeadline(deadline, RuntimeError, bot)
    async with OwnedWindow.personal(bot, budget) as owner:
        await bot.refresh_personal_inventory(timeout=budget.remaining())
        owner.require_current()
        changed = _item_id(bot.inventory_slots.get(source)) != item_id
        if not changed:
            reply = await bot.quick_move_window_slot(source, area="inventory", timeout=budget.remaining())
            owner.require_current()
    if changed:
        return None, "source_changed"
    if reply.stop_reason != "complete" or not reply.confirmed_count:
        return None, reply.stop_reason
    for step in reply.steps:
        slot = step.destination_slot
        if step.confirmed and slot in range(9) and _item_id(bot.inventory_slots.get(slot)) == item_id:
            return slot, "SUCCESS"
    return None, "destination_unobserved"
