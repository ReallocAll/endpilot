"""Inventory Access for the joined player."""

from collections.abc import Callable, Iterable
from typing import Literal

from bedrock_protocol import GameType

from .books import BookEdit, BookSnapshot
from .creative_inventory import CreativeCatalog, CreativeClearResult, CreativeEntry, CreativeInventory
from .entity_state import EntityState
from .fishing import FishingHandler, FishingResult
from .inventory import (
    CursorObservation, EquipmentSlotChange, HeldItemSnapshot, InventorySlotChange, _EquipmentSlot,
)
from .item_use import ItemConsumption, ItemCooldownEvent


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class InventoryAccess:
    def _require_inventory_enabled(self) -> None:
        if not self._inventory_enabled:
            raise RuntimeError("inventory is disabled for this bot")

    @property
    def inventory_observation_epoch(self) -> int | None:
        """None until every main slot is known. Changes after a gap within this connection."""
        self._require_inventory_enabled()
        return joined(self._live.inventory).count_epoch

    def inventory_count(self, item_id: int) -> int:
        """Count items in the latest applied inventory snapshot, which may be stale."""
        self._require_inventory_enabled()
        return joined(self._live.inventory).count_item(item_id)

    async def wait_for_inventory_item_count(
        self, item_id: int, minimum: int, *, timeout: float = 15
    ) -> int:
        """Wait for a server-observed item count to reach the minimum.

        Raise RuntimeError if a main inventory slot update failed and fresh
        server observations have not yet restored the missing slots.
        """
        self._require_inventory_enabled()
        return await joined(self._live.inventory).wait_for_item_count(
            item_id, minimum, timeout=timeout
        )

    async def select_hotbar(self, slot: int) -> None:
        """Request a hotbar slot; observe BDS to confirm the equipped item."""
        self._require_inventory_enabled()
        await joined(self._live.inventory).select_hotbar(slot)

    async def select_hotbar_item(self, item_id: int) -> HeldItemSnapshot | None:
        """Prefer the selected stack, then the first available matching hotbar slot.

        Return None without sending input if no settled stack matches. The
        snapshot describes the next input, not a server equipment receipt.
        This never moves items into the hotbar.
        """
        self._require_inventory_enabled()
        inventory = joined(self._live.inventory)
        if type(item_id) is not int or item_id == 0:
            raise ValueError("item_id must be a nonzero integer")
        if inventory._selection_writes:
            raise RuntimeError("another hotbar selection is in progress")

        def matches(slot):
            item = inventory._confirmed_action_slot(slot)
            return item is not None and item.id == item_id and slot not in inventory._drop_key_counts

        current = inventory.held_item
        if matches(current.slot):
            return current
        slot = next((index for index in range(9) if matches(index)), None)
        if slot is None:
            return None
        expected = inventory._observed_stack(slot)
        order = inventory._applied_selection_order

        def require_stack():
            if self._live.inventory is not inventory:
                raise ConnectionError("session changed during hotbar selection")
            if not matches(slot) or inventory._observed_stack(slot) != expected:
                raise RuntimeError("stack changed during hotbar selection")

        def before_send():
            require_stack()
            if inventory._selection_writes != 1 or inventory._applied_selection_order != order:
                raise RuntimeError("concurrent hotbar selection")

        await inventory.select_hotbar(slot, _before_send=before_send)
        require_stack()
        selected = inventory.held_item
        if selected.slot != slot or inventory._selection_writes:
            raise RuntimeError("hotbar changed during selection")
        return selected

    @property
    def last_cursor_observation(self) -> CursorObservation | None:
        """Read the last server report for the active connection's inventory UI cursor.

        Return None until a report arrives and after the connection ends. The
        cursor may have changed since the report. A stack response can report
        count and stack network ID, while item details require a full descriptor.
        """
        inventory = self._live.inventory
        state = self._session_end_state
        if (inventory is None or (state is not None and state.result is not None)
                or inventory.packets._reader_end_result()[0]):
            return None
        return inventory._last_cursor_observation

    @property
    def held_item(self) -> HeldItemSnapshot:
        """Snapshot the main-hand slot selected for the next input.

        The snapshot carries the latest server description for that slot and
        any local count prediction. The source identifies a default, local
        submission, or server-reported selection for this player.
        """
        self._require_inventory_enabled()
        return joined(self._live.inventory).held_item

    async def wait_for_held_item_change(self, *, timeout: float | None = 15) -> HeldItemSnapshot:
        """Wait for the first changed main-hand snapshot after this call starts.

        A change can follow a successful local submission or a server report
        for this player.
        """
        self._require_inventory_enabled()
        return await joined(self._live.inventory).wait_for_held_item_change(timeout=timeout)

    def get_book(self, slot: int) -> BookSnapshot | None:
        """Read the observed book in a main inventory slot."""
        self._require_inventory_enabled()
        return joined(self._live.books).get(slot)

    async def wait_for_book_update(self, slot: int, *, timeout: float = 15) -> BookSnapshot | None:
        """Wait for an observed book change in this slot, including removal."""
        self._require_inventory_enabled()
        return await joined(self._live.books).wait_for_update(slot, timeout=timeout)

    async def edit_book(
        self, slot: int, operation: BookEdit, page_index: int = 0, text: str = "", other_index: int = 0,
    ) -> None:
        """Submit a page operation on an observed writable book."""
        self._require_inventory_enabled()
        await joined(self._live.books).edit(slot, operation, page_index, text, other_index)

    async def sign_book(self, slot: int, title: str, author: str | None = None) -> None:
        """Submit a signing request with the given author or this player's name."""
        self._require_inventory_enabled()
        await joined(self._live.books).sign(slot, title, author)

    @property
    def inventory_slots(self) -> dict[int, object]:
        """Latest server-described player inventory slots."""
        self._require_inventory_enabled()
        return joined(self._live.inventory).slots

    @_scope_subscription
    def subscribe_inventory_changes(
        self, callback: Callable[[InventorySlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe future server-reported changes in the player's main inventory.

        Each synchronous callback sees the state after a complete update or matched
        verdict. Omit slot to watch every main inventory slot. The returned function
        unsubscribes and can be called repeatedly.
        """
        self._require_inventory_enabled()
        return joined(self._live.inventory).subscribe_inventory_changes(callback, slot=slot)

    @property
    def game_mode(self) -> GameType | None:
        """Server-reported game mode for this player, or None before it is known."""
        return None if self._live.creative is None else self._live.creative.game_mode

    @_scope_subscription
    def subscribe_game_mode(self, callback: Callable[[GameType | None], None]) -> Callable[[], None]:
        """Observe future changes in this player's effective game mode in the joined session.

        The synchronous callback receives the updated game_mode, including None
        when the server reports an unresolved mode. The returned function
        removes this registration and can be called repeatedly.
        """
        creative = self._require_creative_inventory()
        state = self._get_session_end_state()
        joined(state)
        if state.result is not None:
            raise ConnectionError("game mode subscription stream is closed")
        return creative.subscribe_game_mode(callback)

    @property
    def creative_catalog(self) -> CreativeCatalog | None:
        """Latest server-issued creative groups and entries, or None before receipt."""
        return None if self._live.creative is None else self._live.creative.catalog

    def _require_creative_inventory(self) -> CreativeInventory:
        return joined(self._live.creative)

    async def take_creative_item(self, entry: CreativeEntry, slot: int, amount: int = 1, *, timeout: float = 15):
        """Take from the current catalog into a player inventory slot and await BDS's verdict."""
        self._require_inventory_enabled()
        return await self._require_creative_inventory().take(entry, slot, amount, timeout=timeout)

    async def take_creative_item_to_grid(
        self, entry: CreativeEntry, slot: int, amount: int = 1, *, replace: bool = False, timeout: float = 15,
    ):
        """Place a catalog item in an observed personal crafting slot (28–31).

        Pass replace=True to destroy the observed old stack in the same request.
        Return BDS's matching verdict. The stack itself needs a complete server slot observation.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().take_to_grid(
            entry, slot, amount, replace=replace, crafting=self._live.recipes, timeout=timeout,
        )

    async def equip_creative_armor(
        self, entry: CreativeEntry, armor_slot: int, *, replace: bool = False, timeout: float = 15,
    ):
        """Equip one catalog item and return BDS's verdict. Replace can destroy the observed old armor."""
        self._require_inventory_enabled()
        return await self._require_creative_inventory().equip_armor(entry, armor_slot, replace=replace, timeout=timeout)

    async def equip_creative_offhand(self, entry: CreativeEntry, amount: int = 1, *, timeout: float = 15):
        """Equip a plain catalog shield or ordinary arrows in an observed empty offhand.

        Return BDS's matching verdict. Read offhand_item for the server-observed stack.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().equip_offhand(entry, amount, timeout=timeout)

    async def destroy_creative_item(self, slot: int, amount: int, *, timeout: float = 15):
        """Destroy a quantity in a player inventory slot and await BDS's verdict."""
        self._require_inventory_enabled()
        return await self._require_creative_inventory().destroy(slot, amount, timeout=timeout)

    async def fill_creative_slot(self, slot: int, entry: CreativeEntry, count: int = 1, *, timeout: float = 15):
        """Set a player inventory slot from the current catalog and return the ordered verdicts.

        Replacing a different stack can require two requests. An empty tuple means no
        request was needed. Check the observed slot for the final item and count.
        If interrupted, the original exception's creative_progress records each
        prepared request, transport submission, and any confirmed verdict.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().fill(slot, entry, count, timeout=timeout)

    async def clear_creative_slot(self, slot: int, *, timeout: float = 15):
        """Destroy the observed stack, or return None for a confirmed empty slot."""
        self._require_inventory_enabled()
        return await self._require_creative_inventory().clear(slot, timeout=timeout)

    async def clear_creative_grid_slot(self, slot: int, *, timeout: float = 15):
        """Destroy the observed stack in one personal crafting input (28–31).

        Return BDS's matching verdict, or None for a confirmed empty input.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().clear_grid_slot(slot, crafting=self._live.recipes, timeout=timeout)

    async def clear_creative_armor_slot(
        self, armor_slot: int | Literal["head", "chest", "legs", "feet"], *, timeout: float = 15,
    ):
        """Destroy the observed equipment in one slot of the player's creative inventory.

        Return BDS's matching verdict, or None for a confirmed empty slot.
        Read armor_slots for the resulting server observation.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().clear_armor_slot(armor_slot, timeout=timeout)

    async def clear_creative_inventory(
        self, slots: Iterable[int] | None = None, *, include_armor: bool = False,
        include_crafting_grid: bool = False, include_offhand: bool = False, timeout: float = 15,
    ) -> CreativeClearResult:
        """Clear selected observed slots, defaulting to all main inventory slots.

        The result reports each selected slot in order. With include_armor,
        four additional results report armor clearing after the selected main
        slots. If all 36 main inventory slots are confirmed occupied, equipped
        armor is destroyed directly in its slot.
        With include_crafting_grid, four results report the personal crafting
        grid (slots 28–31) after the main inventory and any selected armor.
        With include_offhand, the separate offhand result is checked last.
        Pass slots=() to select just the offhand.
        If interrupted, the original exception's creative_progress carries the
        partial result.
        """
        self._require_inventory_enabled()
        return await self._require_creative_inventory().clear_inventory(
            slots, include_armor=include_armor, timeout=timeout,
            crafting=self._live.recipes if include_crafting_grid else None,
            include_offhand=include_offhand,
        )

    @property
    def armor_slots(self) -> dict[int, object]:
        """Latest server-described armor slots; absent slots are not confirmed empty."""
        self._require_inventory_enabled()
        return joined(self._live.inventory).armor_slots

    @property
    def offhand_item(self):
        """Latest observed offhand item, or None if the server has not described it."""
        self._require_inventory_enabled()
        return joined(self._live.inventory).offhand_item

    @_scope_subscription
    def subscribe_equipment_slot_changes(
        self, callback: Callable[[EquipmentSlotChange], None], *, slot: _EquipmentSlot | None = None,
    ) -> Callable[[], None]:
        """Observe future applied armor and offhand changes during the joined session.

        The synchronous callback sees the updated equipment after each complete
        update or matched verdict. The returned unsubscribe function is idempotent.
        """
        self._require_inventory_enabled()
        return joined(self._live.inventory).subscribe_equipment_slot_changes(callback, slot=slot)

    async def equip_armor(self, source_slot: int, armor_slot: int, *, timeout: float = 15):
        """Return the server's item-stack verdict for an inventory/armor swap."""
        self._require_inventory_enabled()
        return await joined(self._live.inventory).equip_armor(source_slot, armor_slot, timeout=timeout)

    async def unequip_armor(
        self, armor_slot: int | Literal["head", "chest", "legs", "feet"],
        destination_slot: int | None = None, *, timeout: float = 15,
    ):
        """Return the matching BDS verdict for taking armor into inventory.

        Omit the destination to use a confirmed empty main inventory slot.
        An explicit occupied destination swaps stacks.
        """
        self._require_inventory_enabled()
        return await joined(self._live.inventory).unequip_armor(
            armor_slot, destination_slot, timeout=timeout,
        )

    async def equip_offhand(self, source_slot: int, *, timeout: float = 15):
        """Equip an entire inventory stack and return the matching ItemStackResponse.

        Open the player inventory screen first. An occupied offhand swaps stacks.
        """
        self._require_inventory_enabled()
        return await joined(self._live.inventory, self._live.containers).equip_offhand(source_slot, containers=self._live.containers, timeout=timeout)

    async def unequip_offhand(
        self, destination_slot: int | None = None, *, amount: int | None = None, timeout: float = 15,
    ):
        """Move items from the offhand to inventory and return the matching ItemStackResponse.

        Open the player inventory screen first. Omit the destination to move the
        whole stack into the first confirmed empty main inventory slot. An explicit
        occupied slot swaps stacks when amount is omitted. With an explicit slot
        and amount, submit exactly that amount once for BDS to accept or reject.
        """
        self._require_inventory_enabled()
        return await joined(self._live.inventory, self._live.containers).unequip_offhand(
            destination_slot, containers=self._live.containers, amount=amount, timeout=timeout,
        )

    async def drop_inventory_item(self, slot: int, amount: int = 1, *, timeout: float = 15):
        """Return BDS's verdict for dropping an observed inventory stack."""
        self._require_inventory_enabled()
        return await joined(self._live.inventory).drop_item(slot, amount, timeout=timeout)

    async def drop_selected_item(self, whole_stack: bool = False) -> None:
        """Submit the normal drop-key transaction for the selected hotbar item."""
        self._require_inventory_enabled()
        joined(self._live.inventory, self._live.containers)
        await self._live.inventory.drop_selected_item(whole_stack, self._live.containers)

    async def use_item(self) -> None:
        """Submit use of the selected main-hand item in air."""
        self._require_inventory_enabled()
        await joined(self._live.item_use).submit()

    def _require_fishing(self, *, inventory_action: bool = False) -> FishingHandler:
        session = self._session
        if self._fishing_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("fishing is disabled")
        if inventory_action:
            self._require_inventory_enabled()
        return joined(self._live.fishing)

    @property
    def fishing_hook(self) -> EntityState | None:
        """The server-observed hook owned by this player."""
        return self._require_fishing().hook

    async def cast_rod(self, *, timeout: float = 10) -> EntityState:
        """Use the selected fishing rod and wait for an owned hook."""
        return await self._require_fishing(inventory_action=True).cast(timeout=timeout)

    async def wait_for_fishing_bite(self, *, timeout: float = 90) -> EntityState:
        """Observe a bite event on the currently owned hook."""
        return await self._require_fishing().wait_for_bite(timeout=timeout)

    async def reel_rod(self, *, timeout: float = 5) -> FishingResult:
        """Reel the owned hook and observe matching pickup and inventory evidence."""
        return await self._require_fishing(inventory_action=True).reel(timeout=timeout)

    async def cancel_fishing(self, *, timeout: float = 10) -> bool:
        """Recall an owned hook and confirm its removal. Return False when no hook is observed."""
        return await self._require_fishing(inventory_action=True).cancel(timeout=timeout)

    async def fish(
        self, *, bite_timeout: float = 90, cast_timeout: float = 10, reel_timeout: float = 5,
    ) -> FishingResult:
        """Cast, wait for the owned hook's bite, then reel and observe receipt."""
        return await self._require_fishing(inventory_action=True).fish(
            bite_timeout=bite_timeout, cast_timeout=cast_timeout, reel_timeout=reel_timeout,
        )

    @property
    def using_item(self) -> bool | None:
        """Latest server-reported local use flag, including during join, or None if unknown."""
        return joined(self._live.item_use).using_item

    async def wait_for_item_cooldown(
        self, *, category: str | None = None, timeout: float | None = 15,
    ) -> ItemCooldownEvent:
        """Wait for the next server cooldown announcement matching an optional exact category.

        Read the category and starting duration in ticks from the announcement.
        Consumption completion is observed separately through consume.
        """
        return await joined(self._live.item_use).wait_for_cooldown(category=category, timeout=timeout)

    async def release_using_item(self) -> None:
        """Submit release of the selected main-hand item."""
        self._require_inventory_enabled()
        await joined(self._live.item_use).release()

    async def consume(self, *, timeout: float = 5) -> ItemConsumption:
        """Submit use and wait for BDS's completion and selected-slot update.

        The timeout covers position sync, submission and the server response.
        A timeout leaves the outcome unknown. Observe using_item or submit
        release_using_item separately if needed.
        """
        self._require_inventory_enabled()
        return await joined(self._live.item_use).consume(timeout=timeout)
