"""Single-result crafting with exact receipts on an already open workbench."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from .inventory import (
    _PLAYER_CONTAINERS, _WORKBENCH_GRID_SLOTS, _exchange_receipt, _receipt_matches_stack,
)

if TYPE_CHECKING:
    from .client import Client
    from .containers import ContainerWindow


class WorkbenchError(RuntimeError):
    """A failed check or request. An unconfirmed write must be reconciled before retry."""

    def __init__(self, reason: str, message: str, reply=None):
        super().__init__(message)
        self.reason = reason
        self.reply = reply


class _Stack(NamedTuple):
    item_id: int
    count: int
    net_id: int


_EMPTY = _Stack(0, 0, 0)
_INPUT = ("CRAFTING_INPUT_CONTAINER",)


def _matches(reply, names, slot, stack):
    return _receipt_matches_stack(_exchange_receipt(reply, names, slot), stack)


class WorkbenchGrid:
    """Stage one unit per cell and verify one result stack in an empty inventory slot.

    The caller owns the open window and chooses the materials and recipe. Use
    one instance per opening. A cancelled or uncertain write disables it.
    """

    def __init__(self, client: Client, window: ContainerWindow):
        if window.container_type != "WORKBENCH":
            raise ValueError("expected a workbench window")
        self._client = client
        self._window = window
        self._expected = dict.fromkeys(_WORKBENCH_GRID_SLOTS, _EMPTY)
        self._pending = False
        self._busy = False

    def _check(self):
        if self._client.open_window is not self._window:
            raise WorkbenchError("window_changed", "the workbench opening changed")
        if self._busy:
            raise WorkbenchError("busy", "a workbench operation is in progress")
        if self._pending:
            raise WorkbenchError("unconfirmed", "a prior write remains unconfirmed")

    def _inventory(self, slot):
        item = self._client.inventory_slots.get(slot)
        return None if item is None else _Stack(item.id, item.stack_size, item.net_id_variant or 0)

    def _grid(self):
        slots = self._client.confirmed_crafting_slots
        return {slot: None if (item := slots.get(slot)) is None else
                _Stack(item.item_id, item.count, item.net_id or 0) for slot in self._expected}

    def _require_grid(self):
        self._check()
        if self._grid() != self._expected:
            raise WorkbenchError("grid_changed", "the observed workbench grid changed")

    async def wait_empty(self, *, timeout: float = 3):
        """Request missing inventory coverage once. Never clear occupied cells."""
        self._check()
        observed = self._grid()
        if any(item not in (None, _EMPTY) for item in observed.values()):
            raise WorkbenchError("not_empty", "workbench grid is not empty")
        if None in observed.values():
            self._busy = True
            try:
                await self._client.refresh_personal_inventory(timeout=timeout)
            finally:
                self._busy = False
        self._require_grid()

    async def _write(self, call, *args, timeout, **kwargs):
        self._busy = self._pending = True
        try:
            reply = await call(*args, expected_window=self._window, timeout=timeout, **kwargs)
        except Exception as exc:
            raise WorkbenchError("unconfirmed", f"unconfirmed write: {exc}") from exc
        finally:
            self._busy = False
        if self._client.open_window is not self._window:
            raise WorkbenchError("window_changed", "the workbench changed during a write", reply)
        if reply.result.name != "SUCCESS":
            self._pending = False
            raise WorkbenchError("rejected", f"server returned {reply.result.name}", reply)
        return reply

    async def stage(self, source_slot: int, grid_slot: int, item_id: int, *, timeout: float = 15):
        """Move one unit. Return the server reply after verifying both slot corrections."""
        self._require_grid()
        before = self._inventory(source_slot)
        if (not before or before.item_id != item_id or before.count <= 0 or before.net_id <= 0
                or self._expected.get(grid_slot) != _EMPTY):
            raise WorkbenchError("invalid_source", "expected a confirmed material and an empty input cell")
        reply = await self._write(self._client.stage_crafting_ingredient, source_slot, grid_slot,
                                  amount=1, timeout=timeout)
        remaining = before.count - 1
        source = _Stack(item_id, remaining, before.net_id) if remaining else _EMPTY
        observed = self._grid()
        cell = observed[grid_slot]
        if (sum(len(group.slots) for group in reply.containers or ()) != 2
                or self._inventory(source_slot) != source or cell is None or cell[:2] != (item_id, 1)
                or any(cell.net_id == stack.net_id for stack in self._expected.values())
                or (remaining and cell.net_id == before.net_id)
                or not _matches(reply, _PLAYER_CONTAINERS, source_slot, source)
                or not _matches(reply, _INPUT, grid_slot, cell)
                or observed != {**self._expected, grid_slot: cell}):
            raise WorkbenchError("unconfirmed", "transfer receipt and observed grid disagree", reply)
        self._expected[grid_slot] = cell
        self._pending = False
        return reply

    async def craft(self, recipe_id: str | int, destination_slot: int, item_id: int, *,
                    count: int = 1, timeout: float = 15):
        """Require the staged cells to clear and the requested result to appear."""
        self._require_grid()
        if self._inventory(destination_slot) != _EMPTY:
            raise WorkbenchError("destination_occupied", "result slot is not observed empty")
        filled = [slot for slot, stack in self._expected.items() if stack != _EMPTY]
        recipe = self._client.get_recipe(recipe_id)
        if (not filled or recipe is None or len(recipe.results) != 1
                or (recipe.results[0].item_id, recipe.results[0].count) != (item_id, count)):
            raise WorkbenchError("recipe_mismatch", "expected staged inputs and one matching recipe output")
        reply = await self._write(self._client.craft_recipe_grid, recipe_id, destination_slot,
                                  times=1, timeout=timeout)
        output = self._inventory(destination_slot)
        empty = dict.fromkeys(self._expected, _EMPTY)
        if (sum(len(group.slots) for group in reply.containers or ()) != len(filled) + 1
                or output is None or output[:2] != (item_id, count)
                or not _matches(reply, _PLAYER_CONTAINERS, destination_slot, output)
                or not all(_matches(reply, _INPUT, slot, _EMPTY) for slot in filled)
                or self._grid() != empty):
            raise WorkbenchError("unconfirmed", "craft receipt and observed result disagree", reply)
        self._expected = empty
        self._pending = False
        return reply
