"""Container Access for the joined player."""

import asyncio
from collections.abc import Callable, Sequence
from typing import Literal


from .anvil import AnvilPreview
from .containers import BrewingProgress, ContainerSlotChange, ContainerWindow, FurnaceProgress
from .enchanting import Enchanting, EnchantOption
from .inventory import (
    HeldItemStack, _TransferWrite, _stack_snapshot, _validate_inventory_timeout,
)
from ._transfer_receipts import _TransferProgress
from .range_transfer import (
    _organization_window, _perform_range_write, _PLAYER_SIZE,
    RangeTransferResult, _click_window_slot, _drop_cursor_item, _is_survival_cursor_workstation,
    _organize_cursor, _quick_move_window_slot, _swap_window_slot_with_hotbar, _transfer_cursor,
)


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class ContainerAccess:
    @property
    def open_window(self) -> ContainerWindow | None:
        """Latest server-opened window, or None if closed or not yet opened."""
        self._require_inventory_enabled()
        return joined(self._live.containers).window

    @property
    def container_slots(self) -> dict[int, object] | None:
        """Current window slots from BDS; None until initial contents arrive."""
        self._require_inventory_enabled()
        return joined(self._live.containers).slots

    @_scope_subscription
    def subscribe_container_slot_changes(
        self, callback: Callable[[ContainerSlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe subsequent changes to container_slots in the open window.

        Use a logical slot index or None for all slots. Closing or replacing
        the window ends the subscription.
        """
        self._require_inventory_enabled()
        return joined(self._live.containers).subscribe_slot_changes(callback, slot=slot)

    @property
    def crafting_slots(self) -> dict[int, HeldItemStack] | None:
        """Return the last observed input stacks for the open crafting window."""
        return None if self._live.recipes is None else self._live.recipes.crafting_slots

    @property
    def confirmed_crafting_slots(self) -> dict[int, HeldItemStack]:
        """Current crafting inputs, omitting unknown or unconfirmed slots."""
        return {} if self._live.recipes is None else self._live.recipes.confirmed_crafting_slots

    @_scope_subscription
    def subscribe_crafting_slot_changes(
        self, callback: Callable[[ContainerSlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe crafting input changes until the current window closes or changes."""
        self._require_inventory_enabled()
        return joined(self._live.recipes).subscribe_crafting_slot_changes(callback, slot=slot)

    @property
    def enchantment_seed_at_join(self) -> int | None:
        """Return the signed enchantment seed from StartGame, or None without an active session.

        This login snapshot can differ from the server's current enchantment seed after enchanting.
        """
        session = self._session
        state = self._get_session_end_state()
        if session is None or state is None or state.result is not None:
            return None
        return session.enchantment_seed_at_join

    def _require_enchanting(self) -> Enchanting:
        self._require_inventory_enabled()
        return joined(self._live.enchanting)

    @property
    def enchant_options(self) -> tuple[EnchantOption, ...] | None:
        """Latest observed choices in current button order, or None until observed."""
        return self._require_enchanting().options

    async def wait_for_enchant_options(self, *, timeout: float = 15) -> tuple[EnchantOption, ...]:
        """Wait for an observed list in the active enchanting table, including an empty list."""
        return await self._require_enchanting().wait_for_options(timeout=timeout)

    async def wait_for_enchant_choices(self, *, timeout: float = 15) -> tuple[EnchantOption, ...]:
        """Wait for usable options for the observed input, in server button order.

        Wait for each input change's server reply before using the returned choices.
        """
        return await self._require_enchanting().wait_for_choices(timeout=timeout)

    @property
    def enchanting_slots(self) -> dict[int, object]:
        """Stacks at 14 (input) and 15 (lapis), including metadata when received."""
        return self._require_enchanting().slots

    async def stage_enchanting_item(
        self, source_slot: int, table_slot: int = 14, amount: int = 1, *, timeout: float = 15,
    ):
        """Move an inventory stack into the active enchanting table and await its reply."""
        return await self._require_enchanting().transfer(
            source_slot, table_slot, amount, into_table=True, timeout=timeout,
        )

    async def take_enchanting_item(
        self, table_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15,
    ):
        """Retrieve a stack from the active enchanting table and await its reply."""
        return await self._require_enchanting().transfer(
            destination_slot, table_slot, amount, into_table=False, timeout=timeout,
        )

    async def enchant(self, option: int, *, timeout: float = 15):
        """Select an observed enchanting button and await the server's verdict.

        Confirmed Creative mode uses only the staged input. Other modes
        require observed lapis. The verdict can omit the result's metadata.
        """
        return await self._require_enchanting().select(option, timeout=timeout)

    async def wait_for_virtual_container(self, *, timeout: float = 15) -> ContainerWindow:
        """Return the server-opened virtual container, or wait for its arrival.

        The server's script opens the window; there is no client open request.
        The window includes its initial slots, accessible through container_slots.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).wait_for_virtual_open(timeout=timeout)

    async def wait_for_container_slots(self, *, timeout: float = 15) -> dict[int, object]:
        """Wait for server-reported slots of the currently open container."""
        self._require_inventory_enabled()
        return await joined(self._live.containers).wait_for_slots(timeout=timeout)

    async def wait_for_container_item(
        self, slot: int, item_id: int, *, count: int = 1, timeout: float = 15,
    ) -> object:
        """Return a server-observed stack of the requested item in the current window.

        Match an already observed stack or wait until the slot reports at least
        count items. Raise TimeoutError if the deadline expires and RuntimeError
        if the window closes or changes. This does not move or reserve the item.
        """
        self._require_inventory_enabled()
        containers = joined(self._live.containers)
        if type(slot) is not int or slot < 0:
            raise ValueError("container slot must be a nonnegative integer")
        if type(item_id) is not int or item_id == 0:
            raise ValueError("item_id must be a nonzero integer")
        if type(count) is not int or count < 1:
            raise ValueError("count must be a positive integer")
        _validate_inventory_timeout(timeout)

        def matches(slots):
            item = slots.get(slot)
            return (item is not None and item.id == item_id and item.stack_size >= count
                    and not containers._transfer_slot_is_unconfirmed(slot, containers._block_transfer_endpoint(slot)))

        slots = await containers.wait_for_slots(timeout=timeout, _matches=matches)
        return slots[slot]

    def preview_anvil(self, new_name: str | None = None) -> AnvilPreview | None:
        """Estimate the level cost and material count for the current anvil inputs.

        The preview uses observed vanilla item data in Survival on protocol 2225.
        It returns None for missing observations or unsupported operations. It
        sends no packets and works without a known experience level or destination.
        Use the same new_name for preview and submission, either None or a
        nonempty string.
        """
        if not self._inventory_enabled:
            return None
        session = self._session
        joined(self._live.containers, session)
        return self._live.containers.preview_anvil(new_name, session.item_names, game_mode=self.game_mode)

    async def apply_anvil(
        self, destination_slot: int, new_name: str | None = None, *,
        material_count: int | None = None, timeout: float = 15,
    ):
        """Commit the open anvil in survival or creative and await BDS's verdict.

        The server-observed game mode must still match when the request is sent.
        Stage the item in slot 1 and any material in slot 2 using
        put_into_container. The destination must be an observed empty slot.
        Omitting the name during a repair can restore the item's default name
        and add a level to the cost. Pass the existing custom name to keep it.
        Supply material_count when you know the amount the recipe requires.
        The default submits the entire staged material stack. BDS validates
        the requested amount and the cost. Read the verdict for name and damage
        corrections and a full inventory observation for the item metadata.
        """
        self._require_inventory_enabled()
        joined(self._live.containers)
        mode = self.game_mode
        game_type = self.protocol.binding.GameType
        if mode not in (game_type.SURVIVAL, game_type.CREATIVE):
            raise RuntimeError("anvil transactions require an observed survival or creative game mode")

        def check_game_mode():
            if self.game_mode != mode:
                raise RuntimeError("game mode changed before anvil submission")

        return await self._live.containers.apply_anvil(
            destination_slot, new_name, material_count=material_count, timeout=timeout, check_game_mode=check_game_mode,
        )

    async def apply_smithing(self, recipe_id: str | int, destination_slot: int, *, timeout: float = 15):
        """Take one vanilla netherite upgrade from the open smithing table in Survival.

        Stage the base, material and template in slots 0, 1 and 2. Supply an
        observed recipe ID and empty main inventory destination. Return the
        matching server verdict. The verdict supplies slot counts and stack
        IDs. A full inventory observation independently describes the output.
        """
        recipes = self._require_recipe_catalog(inventory_action=True)
        if self.game_mode != self.protocol.binding.GameType.SURVIVAL:
            raise RuntimeError("smithing transactions require an observed Survival game mode")
        return await self._live.containers.apply_smithing(recipes, recipe_id, destination_slot, timeout=timeout)

    @property
    def furnace_progress(self) -> FurnaceProgress | None:
        """Read the open furnace-family window's progress, with None for unreported fields."""
        self._require_inventory_enabled()
        return joined(self._live.containers).furnace_progress

    async def wait_for_furnace_progress(self, *, timeout: float = 15) -> FurnaceProgress:
        """Wait for the next recognized update for the current furnace window.

        Ingredient, fuel and result are slots 0, 1 and 2 in container_slots.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).wait_for_furnace_progress(timeout=timeout)

    @_scope_subscription
    def subscribe_furnace_progress(self, callback: Callable[[FurnaceProgress], None]) -> Callable[[], None]:
        """Observe each supported packet for the open furnace, including repeated values.

        The subscription ends when the window closes or changes. Use the
        returned function to unsubscribe sooner.
        """
        self._require_inventory_enabled()
        return joined(self._live.containers).subscribe_furnace_progress(callback)

    @property
    def brewing_progress(self) -> BrewingProgress | None:
        """Read the open brewing stand's brew ticks and fuel units, if reported."""
        self._require_inventory_enabled()
        return joined(self._live.containers).brewing_progress

    async def wait_for_brewing_progress(self, *, timeout: float = 15) -> BrewingProgress:
        """Wait for the next recognized progress report for the open brewing stand."""
        self._require_inventory_enabled()
        return await joined(self._live.containers).wait_for_brewing_progress(timeout=timeout)

    async def take_from_container(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Return the server's item-stack verdict; response slots update observed state.

        For a horse opened with open_entity_container(), take one saddle from
        slot 0 or one piece of horse armor from slot 1 into a confirmed empty
        main inventory slot. A complete donkey or mule equipment window also
        supports taking one saddle from its declared slot 0.
        For a chested donkey or mule, take up to amount from observed cargo
        slot 1 through 15 into a main inventory slot that is empty or contains
        the same item type. The server decides stack compatibility and how
        many items fit. A chested llama uses the same rules for slots 1 through
        the last slot of its complete observed cargo layout.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).take_from_container(
            source_slot, destination_slot, amount, timeout=timeout
        )

    async def move_inventory_item(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Split or merge a player stack and return the matching BDS verdict."""
        self._require_inventory_enabled()
        return await joined(self._live.inventory).move_item(
            source_slot, destination_slot, amount, timeout=timeout
        )

    async def take_inventory_to_cursor(
        self, source_slot: int, *, half: bool = False, timeout: float = 15,
    ) -> RangeTransferResult:
        """Take a whole observed main inventory stack or round up half onto the current cursor.

        In protocol 2225 survival, this also works in a current ordinary brewing
        stand, furnace, smoker or blast furnace with a complete slot layout.
        """
        self._require_inventory_enabled()
        if type(half) is not bool:
            raise ValueError("half must be a boolean")
        return await _transfer_cursor(self, source_slot, mode="take_half" if half else "take", timeout=timeout)

    async def take_container_to_cursor(
        self, source_slot: int, *, half: bool = False, timeout: float = 15,
    ) -> RangeTransferResult:
        """Take a whole observed ordinary chest stack or round up half onto the current cursor."""
        self._require_inventory_enabled()
        if type(half) is not bool:
            raise ValueError("half must be a boolean")
        return await _transfer_cursor(
            self, source_slot, mode="take_half" if half else "take", area="container", timeout=timeout,
        )

    async def place_one_from_cursor(
        self, destination_slot: int, *, destination_area: Literal["inventory", "container"] = "inventory",
        timeout: float = 15,
    ) -> RangeTransferResult:
        """Place one cursor item into a compatible or empty main inventory or ordinary chest slot.

        In protocol 2225 survival, main inventory also works in a current ordinary
        brewing stand, furnace, smoker or blast furnace with a complete slot layout.
        """
        self._require_inventory_enabled()
        return await _transfer_cursor(self, destination_slot, mode="place_one", area=destination_area, timeout=timeout)

    async def return_cursor_to_inventory(
        self, destination_slots: range, *, timeout: float = 15,
    ) -> RangeTransferResult:
        """Return the observed cursor stack to compatible or empty main inventory slots in the range.

        In protocol 2225 survival, this also works in a current ordinary brewing
        stand, furnace, smoker or blast furnace with a complete slot layout and
        a cursor observation in that window.
        Items that do not fit in the authorized slots stay on the cursor.
        """
        self._require_inventory_enabled()
        return await _transfer_cursor(self, destination_slots, mode="return", timeout=timeout)

    async def return_cursor_to_container(
        self, destination_slots: range, *, timeout: float = 15,
    ) -> RangeTransferResult:
        """Return the observed cursor stack to compatible or empty ordinary chest slots in the range."""
        self._require_inventory_enabled()
        return await _transfer_cursor(self, destination_slots, mode="return", area="container", timeout=timeout)

    async def drop_cursor_item(self, *, whole_stack: bool = False, timeout: float = 15):
        """Drop one item or the whole observed cursor stack from a survival inventory or ordinary chest.

        Return the matching BDS item-stack verdict, or None for an observed empty cursor.
        A verdict confirms the inventory request and does not wait for the dropped entity.
        """
        self._require_inventory_enabled()
        return await _drop_cursor_item(self, whole_stack=whole_stack, timeout=timeout)

    async def click_window_slot(
        self, slot: int, *, area: Literal["inventory", "container", "crafting", "armor", "offhand"] = "inventory",
        button: Literal["left", "right"] = "left", timeout: float = 15,
    ):
        """Click an observed inventory, container, crafting, armor or offhand slot.

        In protocol 2225 survival, main inventory also works in a current ordinary
        brewing stand, furnace, smoker or blast furnace with a complete slot layout.
        Either button swaps the entire stacks when the observed main inventory
        slot and cursor hold different item types, as in a brewing stand or blast furnace.

        Crafting uses native slots 28–31 in a survival inventory window or
        slots 32–40 at a workbench in survival. Armor uses slots 0–3 (head,
        chest, legs, feet) in a survival inventory window. Offhand uses slot 0
        in your own survival inventory window. The server decides which items
        can be placed in the offhand.
        Return the matching BDS item-stack verdict, or None for two empty slots
        or an observed compatible full stack. Each click submits at most one request.
        """
        self._require_inventory_enabled()
        return await _click_window_slot(self, slot, area=area, button=button, timeout=timeout)

    async def move_inventory_stack(
        self, source_slot: int, destination_slot: int, *, timeout: float = 15,
    ) -> RangeTransferResult:
        """Move one entire stack to a specified empty personal slot in survival.

        Requires an open personal inventory on an ordinary survival protocol. Never
        merge, split across requests, drop items or retry an uncertain write.
        """
        self._require_inventory_enabled()
        if (source_slot == destination_slot or any(type(i) is not int or i not in range(_PLAYER_SIZE)
                                                   for i in (source_slot, destination_slot))):
            raise ValueError("choose distinct player slots from 0 through 35")
        inventory, _, _, width, current = _organization_window(self, timeout, personal_only=True)
        if width is not None:
            raise RuntimeError("open the personal inventory before moving a stack")
        read = inventory._known_main_transfer_slot
        source, destination = read(source_slot), read(destination_slot)
        if source is None or destination is None:
            return RangeTransferResult(0, (), "unobserved")
        if not source.id:
            return RangeTransferResult(0, (), "source_exhausted")
        if destination.id:
            return RangeTransferResult(source.stack_size, (), "destination_occupied")

        progress = _TransferProgress(source.stack_size)
        step = _TransferWrite(source_slot, destination_slot, source.stack_size, (source, destination))

        async def send(write, left):
            return await inventory.move_item(
                write.source, write.destination, write.amount, timeout=left, _window_is_current=current,
                _expected_slots=tuple(map(_stack_snapshot, write.expected)), _on_range_confirmed=write.confirm,
            )

        try:
            stop = await _perform_range_write(progress, step, timeout, send, after_reply=current, exact=True)
            if stop is None:
                origin, target = read(source_slot), read(destination_slot)
                if (origin is None or origin.id or target is None or target.id != source.id
                        or target.stack_size != step.amount):
                    stop = "unconfirmed"
            return progress.result(stop or "complete")
        except (Exception, asyncio.CancelledError) as error:
            progress.attach_to(error)
            raise

    async def quick_move_window_slot(
        self, slot: int, *, area: Literal["inventory", "container"] = "inventory", timeout: float = 15,
    ) -> RangeTransferResult:
        """Shift-click an observed stack without changing the cursor in survival.

        Move between storage and main inventory (2225), or between the hotbar and
        slots 9–35 in the personal inventory on ordinary survival protocols. Merge first, then fill empty
        slots, each in ascending slot order. The result reports confirmed moves.
        """
        self._require_inventory_enabled()
        return await _quick_move_window_slot(self, slot, area=area, timeout=timeout)

    async def swap_window_slot_with_hotbar(
        self, slot: int, hotbar_slot: int, *, area: Literal["inventory", "container"] = "inventory", timeout: float = 15,
    ):
        """Exchange an observed slot with hotbar index 0–8 without changing the cursor.

        Use personal inventory or a supported storage window in protocol 2225
        survival. Return the matching server verdict, or None for a no-op.
        An occupied storage exchange follows the ordinary storage swap rules.
        """
        self._require_inventory_enabled()
        return await _swap_window_slot_with_hotbar(self, slot, hotbar_slot, area=area, timeout=timeout)

    async def distribute_cursor(
        self, slots: Sequence[int], *, area: Literal["inventory", "container"] = "inventory",
        mode: Literal["one", "even"] = "even", timeout: float = 15,
    ) -> RangeTransferResult:
        """Place one or an equal share of the cursor stack into selected compatible slots.

        Supply distinct slots in the desired order. Even distribution leaves
        remainders and amounts that do not fit on the cursor. Each confirmed
        step remains applied if a later step stops.
        """
        self._require_inventory_enabled()
        if mode not in ("one", "even"):
            raise ValueError("mode must be 'one' or 'even'")
        return await _organize_cursor(self, slots, area=area, mode=mode, timeout=timeout)

    async def collect_to_cursor(
        self, slots: Sequence[int], *, area: Literal["inventory", "container"] = "inventory", timeout: float = 15,
    ) -> RangeTransferResult:
        """Collect exactly matching observed stacks into an occupied cursor up to its stack limit.

        Visit distinct slots in the supplied order. A matching description
        includes the item data. Each confirmed step remains applied on a stop.
        """
        self._require_inventory_enabled()
        return await _organize_cursor(self, slots, area=area, mode="collect", timeout=timeout)

    async def swap_cursor_with_inventory(self, slot: int, *, timeout: float = 15):
        """Swap different occupied cursor and main-inventory stacks in a supported window.

        Use a workbench, a personal inventory or a current ordinary brewing stand,
        furnace, smoker or blast furnace with a complete layout in survival.
        Return the matching BDS item-stack verdict. Both endpoint corrections
        must corroborate the exchange before it updates the slot descriptions.
        """
        self._require_inventory_enabled()
        inventory, containers, window = self._live.inventory, self._live.containers, self.open_window
        joined(inventory)
        workstation_is_current = None
        if _is_survival_cursor_workstation(self, window):
            layout = containers._layout_token
            mode_generation = inventory._game_mode_generation()

            def workstation_is_current():
                return (containers._layout_token is layout and inventory._game_mode_generation() is mode_generation
                        and _is_survival_cursor_workstation(self, window))

        return await inventory.swap_cursor_with_inventory(
            window, slot, timeout=timeout, _workstation_is_current=workstation_is_current,
        )

    async def swap_cursor_with_container(self, slot: int, *, timeout: float = 15):
        """Swap different occupied stacks on the cursor and in an observed ordinary chest slot.

        Return the matching BDS item-stack verdict. Both endpoint corrections
        must corroborate the exchange before it updates the slot descriptions.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).swap_cursor(slot, timeout=timeout)

    async def swap_inventory_items(
        self, source_slot: int, destination_slot: int, *, timeout: float = 15
    ):
        """Swap player slots; return the matching BDS item-stack verdict."""
        self._require_inventory_enabled()
        return await joined(self._live.inventory).swap_items(
            source_slot, destination_slot, timeout=timeout
        )

    async def swap_container_items(
        self, container_slot: int, other_slot: int, *,
        other_area: Literal["container", "inventory"] = "container", timeout: float = 15,
    ):
        """Swap two occupied, different stacks using an observed storage window.

        Use a single chest or a verified double chest with the other slot in
        the same chest or in main inventory. A bound chest minecart needs all
        27 observed slots. Its other slot can be in the same minecart or in
        main inventory. A bound hopper minecart with all 5 slots can exchange
        with main inventory. An observed barrel, vanilla shulker box or
        personal ender chest with all 27 slots can also exchange with main inventory.
        Return the matching BDS verdict. Matched corrections to both endpoints
        update the observed slots when they corroborate the exchange.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).swap_items(
            container_slot, other_slot, other_area=other_area, timeout=timeout
        )

    async def put_into_container(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Return the server's verdict for inventory-to-container transfer.

        For a horse opened with open_entity_container(), put one saddle into
        slot 0 or one piece of horse armor into slot 1 from main inventory.
        A complete donkey or mule equipment window also supports putting one
        saddle from main inventory into its declared slot 0. The equipment
        slot must be confirmed empty.
        For a chested donkey or mule, put up to amount from an observed main
        inventory slot into cargo slot 1 through 15. The cargo slot must be
        empty or contain the same item type. The server decides stack
        compatibility and how many items fit. A chested llama uses the same
        rules for slots 1 through the last slot of its complete observed cargo
        layout.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).put_into_container(
            source_slot, destination_slot, amount, timeout=timeout
        )

    async def open_inventory_screen(self, *, timeout: float = 15) -> ContainerWindow:
        """Open the player inventory UI and await its server-created window.

        Raise RuntimeError if another player inventory open is in progress.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).open_inventory_screen(timeout=timeout)

    async def refresh_personal_inventory(self, *, timeout: float = 15) -> None:
        """Refresh main inventory and cursor content in a supported personal inventory or workbench.

        At a workbench, also wait for all nine input slots in the player UI.
        """
        self._require_inventory_enabled()
        await joined(self._live.containers).refresh_personal_inventory(timeout=timeout, crafting=self._live.recipes)

    def container_close_requested(self, window: ContainerWindow) -> bool | None:
        """Return whether closing this exact live window may already have been submitted.

        None means the window is no longer current or the session is unavailable.
        True does not confirm server closure.
        """
        self._require_inventory_enabled()
        if self._live.containers is None:
            return None
        return self._live.containers.close_requested(window)

    async def close_container(
        self, *, timeout: float = 15, expected_window: ContainerWindow | None = None,
    ) -> ContainerWindow | None:
        """Close the active window; wait for the matching server close packet.

        With expected_window, only close that exact SDK window instance. Return
        None without closing a replacement, even if it has the same server ID.
        An exact-window call joins an already requested close without resending.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).close_window(timeout=timeout, _expected_window=expected_window)

    async def wait_for_container_close(self, *, timeout: float = 15):
        """Observe the active window closing; return BDS's typed close packet.

        Does not send a close request. Arm before a possible server-initiated close.
        """
        self._require_inventory_enabled()
        return await joined(self._live.containers).wait_for_close(timeout=timeout)
