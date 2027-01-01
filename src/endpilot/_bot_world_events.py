"""World Events for the joined player."""

from collections.abc import Callable
from typing import Any, Literal

from bedrock_protocol import GameType, GeneratorType

from .authentication import (
    SubmittedClientSettings,
)
from .boss_bars import BossBar, BossBarEvent, BossBarEventKind, BossBarsHandler
from .containers import ContainerWindow
from .dimension_transition import DimensionTransition
from .recipes import Recipe, RecipeDeltaPlan, Recipes
from .scoreboard import ScoreboardHandler, ScoreboardObserver, ScoreboardSnapshot
from .protocol import RawPacket, _supports_feature
from .world_environment import Weather, WorldRule, WorldSpawn, WorldTime
from .world_feedback import (
    BlockEvent, ParticleEvent, SoundEvent, SoundKind, WorldFeedbackHandler,
)


from ._bot_features import joined
from ._bot_scope import _scope_subscription

def _client_option(enum_type, name):
    if not isinstance(name, str) or name == "COUNT" or name not in enum_type.__members__:
        raise ValueError(f"{name!r} is not a {enum_type.__name__} option")
    return enum_type[name]


class WorldEvents:
    @property
    def active_dimension_change(self) -> DimensionTransition | None:
        """Return the local player's current server-directed dimension transition, if any."""
        return joined(self._session)._dimensions.active

    @property
    def is_changing_dimension(self) -> bool:
        """Whether the local player is in a server-directed dimension transition."""
        return self.active_dimension_change is not None

    async def wait_for_dimension_change(self, *, timeout: float | None = 15) -> DimensionTransition:
        """Wait for the current or next transition to complete its loading exchange."""
        return await joined(self._session)._dimensions.wait(timeout)

    @_scope_subscription
    def subscribe_dimension_changes(self, callback: Callable[[DimensionTransition], None]) -> Callable[[], None]:
        """Observe completed local player dimension changes in the joined session.

        The synchronous callback receives the immutable transition after the
        client's acknowledgment has been sent. Register again after reconnecting.
        The returned function unsubscribes and can be called repeatedly.
        """
        session = self._session
        state = self._get_session_end_state()
        joined(session, state)
        if state.result is not None:
            raise ConnectionError("dimension transition stream is closed")
        return session._dimensions.subscribe(callback, session_ended=lambda: state.result is not None)

    @property
    def boss_bars(self) -> tuple[BossBar, ...]:
        """Return immutable snapshots of the boss bars visible to this bot."""
        return self._require_boss_bars().snapshot()

    async def wait_for_boss_bar(
        self, *, kind: BossBarEventKind | None = None, boss_id: int | None = None,
        timeout: float = 15,
    ) -> BossBarEvent:
        """Wait for the next matching boss bar change dispatched after this wait starts."""
        return await self._require_boss_bars().wait_for_event(kind=kind, boss_id=boss_id, timeout=timeout)

    def _require_boss_bars(self) -> BossBarsHandler:
        if self._live.boss_bars is not None:
            return self._live.boss_bars
        session = self._session
        if self._boss_bars_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("boss bars are disabled")
        raise RuntimeError("player has not joined")

    def get_pending_form(self, form_id: int | RawPacket | None = None) -> dict | None:
        """Return an independent snapshot by ID, by the received raw request, or for the latest form."""
        return joined(self._live.forms).get_pending(form_id)

    async def answer_form(self, response: Any, form_id: int | RawPacket | None = None) -> None:
        """Submit a typed answer by ID, by the received raw request, or to the latest pending form."""
        await joined(self._live.forms).answer(response, form_id)

    async def close_form(self, reason: str = "USER_CLOSED", form_id: int | RawPacket | None = None) -> None:
        """Submit a cancellation by ID, by the received raw request, or to the latest pending form."""
        await joined(self._live.forms).dismiss(reason, form_id)

    @property
    def scoreboard(self) -> ScoreboardSnapshot:
        """Take an independent snapshot of this session's observed scoreboard."""
        return self._require_scoreboard().snapshot()

    @_scope_subscription
    def subscribe_scoreboard(self, callback: ScoreboardObserver) -> Callable[[], None]:
        """Observe future scoreboard changes in this session and return an unsubscribe function.

        After applying a packet, call the synchronous callback with its ordered
        tuple of changes. The changes retain intermediate values within the packet.
        A batch goes to the observers registered when its delivery begins. Any
        subscription changes made by a callback take effect with the next batch.
        """
        return self._require_scoreboard().subscribe(callback)

    def _require_scoreboard(self) -> ScoreboardHandler:
        scoreboard = self._live.scoreboard
        if scoreboard is not None:
            return scoreboard
        session = self._session
        if self._scoreboard_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("scoreboard is disabled")
        raise RuntimeError("player has not joined")

    @property
    def world_time(self) -> WorldTime:
        """Return the latest server-observed world time and named clocks."""
        return joined(self._live.environment).time()

    @property
    def weather(self) -> Weather:
        """Return the weather state announced by the server for this world."""
        return joined(self._live.environment).weather

    @property
    def world_rules(self) -> tuple[WorldRule, ...]:
        """Return the last announced values and edit flags for known world rules."""
        return joined(self._live.environment).rules()

    @property
    def invisible_armor_enabled(self) -> bool | None:
        """Last advertised invisibleArmor game rule, not the player's armor state."""
        if (not _supports_feature(self.protocol.number, "armor_visibility_request")
                or self._live.environment is None or self.session_end is not None):
            return None
        return next((rule.value for rule in self.world_rules
                     if rule.name.lower() == "invisiblearmor" and type(rule.value) is bool), None)

    @property
    def armor_hidden(self) -> bool | None:
        """Last server-observed armor-hidden flag, not rendered appearance."""
        if self._live.player_state is None or self.session_end is not None:
            return None
        return self._live.player_state.armor_hidden

    async def set_armor_hidden(self, hidden: bool) -> None:
        """Send a visibility preference, not confirmation of server acceptance or appearance."""
        if type(hidden) is not bool:
            raise TypeError("hidden must be bool")
        if not _supports_feature(self.protocol.number, "armor_visibility_request"):
            raise NotImplementedError("armor visibility requests are supported on protocol 2259")
        packets = self.packets
        if not packets.protocol.supports_feature("armor_visibility_request"):
            raise NotImplementedError("armor visibility requests are supported on protocol 2259")
        await packets.send(packets.protocol.binding.PlayerToggleArmorVisibilityRequestPacket(hide_armor=hidden))

    @property
    def world_difficulty(self) -> int | None:
        """Return this session's latest advertised difficulty, if known."""
        environment = self._live.environment
        return None if environment is None else environment.difficulty

    @property
    def world_hardcore(self) -> bool | None:
        """Return this session's advertised hardcore setting, if known."""
        environment = self._live.environment
        return None if environment is None else environment.hardcore

    @property
    def advertised_world_generator(self) -> GeneratorType | int | None:
        """Return the generator declared at login, or None without an active session."""
        environment = self._live.environment
        if environment is None or self.session_end is not None:
            return None
        return environment.advertised_generator

    @property
    def world_spawn(self) -> WorldSpawn | None:
        """Return this session's latest public spawn advertisement, if known."""
        environment = self._live.environment
        return None if environment is None else environment.world_spawn

    @_scope_subscription
    def subscribe_world_spawn_changes(self, callback: Callable[[WorldSpawn], None]) -> Callable[[], None]:
        """Observe public spawn changes advertised to the currently joined session.

        A synchronous callback receives the new immutable WorldSpawn after world_spawn
        is updated by a WORLD_SPAWN packet. The initial value is available in world_spawn.
        The returned function unsubscribes and can be called repeatedly.
        """
        environment = self._live.environment
        state = self._get_session_end_state()
        joined(environment, state)
        if state.result is not None:
            raise ConnectionError("world spawn subscription stream is closed")
        return environment.subscribe_world_spawn_changes(callback)

    async def wait_for_world_time_update(self, *, timeout: float = 15) -> WorldTime:
        """Wait for the next packet that changes the observed time snapshot."""
        return await joined(self._live.environment).wait_for_time_update(timeout)

    async def wait_for_weather_update(self, *, timeout: float = 15) -> Weather:
        """Wait for the next packet that changes the observed weather snapshot."""
        return await joined(self._live.environment).wait_for_weather_update(timeout)

    async def wait_for_world_rules_update(self, *, timeout: float = 15) -> tuple[WorldRule, ...]:
        """Wait for the next change in observed world rules."""
        return await joined(self._live.environment).wait_for_rules_update(timeout)

    async def wait_for_sound(
        self, name: str | None = None, *, kind: SoundKind | None = None, timeout: float = 15,
    ) -> SoundEvent:
        """Wait for the next matching server sound packet."""
        return await self._require_feedback().wait_for_sound(name, kind, timeout)

    @_scope_subscription
    def subscribe_sound(
        self, callback: Callable[[SoundEvent], None], *, name: str | None = None, kind: SoundKind | None = None,
    ) -> Callable[[], None]:
        """Call a synchronous observer for each future matching sound and return an unsubscribe function."""
        return self._require_feedback().subscribe_sound(callback, name=name, kind=kind)

    async def wait_for_particle(
        self, name: str | None = None, *, include_unnamed: bool = False, timeout: float = 15,
    ) -> ParticleEvent:
        """Wait for the next matching particle. Opt in to unnamed events when no name is specified."""
        return await self._require_feedback().wait_for_particle(name, timeout, include_unnamed=include_unnamed)

    @_scope_subscription
    def subscribe_particle(
        self, callback: Callable[[ParticleEvent], None], *, name: str | None = None, include_unnamed: bool = False,
    ) -> Callable[[], None]:
        """Call a synchronous observer for each future matching particle and return an unsubscribe function.

        Set ``include_unnamed=True`` to also receive classified unnamed events when no name is specified.
        """
        return self._require_feedback().subscribe_particle(callback, name=name, include_unnamed=include_unnamed)

    async def wait_for_block_event(
        self, position: tuple[float, float, float] | None = None, *, kind: str | None = None, timeout: float = 15,
    ) -> BlockEvent:
        """Wait for the next matching block feedback event in the server stream."""
        return await self._require_feedback().wait_for_block_event(position, kind, timeout)

    @_scope_subscription
    def subscribe_block_events(
        self, callback: Callable[[BlockEvent], None], *,
        position: tuple[float, float, float] | None = None, kind: str | None = None,
    ) -> Callable[[], None]:
        """Call a synchronous observer for each future matching block event and return an unsubscribe function."""
        return self._require_feedback().subscribe_block_events(callback, position=position, kind=kind)

    def _require_feedback(self) -> WorldFeedbackHandler:
        if self._live.feedback is not None:
            return self._live.feedback
        session = self._session
        if self._feedback_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("world feedback is disabled")
        raise RuntimeError("player has not joined")

    def _require_recipe_catalog(self, *, inventory_action: bool = False) -> Recipes:
        session = self._session
        catalog_enabled = self._recipe_catalog_option is True
        if not catalog_enabled and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("recipe catalog is disabled")
        if inventory_action:
            self._require_inventory_enabled()
        if not catalog_enabled or self._live.recipes is None:
            raise RuntimeError("player has not joined")
        return self._live.recipes

    @property
    def recipes(self) -> tuple[Recipe, ...]:
        """Current server-issued recipes, not locally assumed vanilla recipes."""
        return self._require_recipe_catalog().snapshot()

    def get_recipe(self, recipe_id: str | int) -> Recipe | None:
        """Find a server-issued recipe by string ID or network ID."""
        return self._require_recipe_catalog().get(recipe_id)

    def plan_recipe_delta(
        self, recipe_id: str | int, *, times: int = 1, allowed_items: tuple[str, ...] | None = None,
    ) -> RecipeDeltaPlan | None:
        """Estimate the main inventory change for one material assignment, without sending packets.

        Restrict inputs to exact registry names with allowed_items. This
        does not reserve inventory or constrain automatic crafting.
        Materials are grouped by Recipe.ingredients. Delta counts are signed
        and include every output and any variants that cancel to zero.
        Return None if the active catalog and observed inventory do not
        establish a plan. This can be called with no window or with a locked
        recipe. Check discovery and execution separately for crafting access.
        """
        if not isinstance(times, int) or isinstance(times, bool) or times <= 0:
            raise ValueError("times must be a positive integer")
        if allowed_items is not None and (not isinstance(allowed_items, tuple)
                or any(not isinstance(name, str) or not name for name in allowed_items)):
            raise ValueError("allowed_items must be a tuple of nonempty item names")
        state = self._get_session_end_state()
        if self._session is None or state is None or state.result is not None:
            return None
        return self._require_recipe_catalog().plan_delta(recipe_id, times, allowed_items)

    @property
    def limited_crafting(self) -> bool | None:
        """Server's doLimitedCrafting rule, or None before it is observed."""
        return None if self._live.environment is None else self._live.environment.limited_crafting

    @property
    def unlocked_recipe_ids(self) -> frozenset[str]:
        """Recipe book IDs known to be unlocked for this player."""
        return self._require_recipe_catalog().unlocked_ids

    def recipes_all(self, item: str, aux_value: int | None = None, *,
                    crafting_table: bool = True, grid_size: Literal[2, 3] | None = None) -> tuple[Recipe, ...]:
        """Catalog matches for this output in a 2x2 or 3x3 grid.

        Specify grid_size to query either size without opening a window. With
        grid_size=None, an open workbench selects 3x3 when crafting_table is
        true, and other cases use 2x2. crafting_table=False only allows 2x2.
        The catalog includes recipes regardless of materials or recipe-book
        membership.
        """
        return self._require_recipe_catalog().recipes_all(item, aux_value, crafting_table=crafting_table, grid_size=grid_size)

    def recipes_for(self, item: str, aux_value: int | None = None, min_result_count: int = 1, *,
                    crafting_table: bool = True, grid_size: Literal[2, 3] | None = None) -> tuple[Recipe, ...]:
        """Catalog matches with known permission and carried ingredients for the requested output.

        Grid selection follows recipes_all(). Each server recipe is checked
        individually. Materials already staged in the grid are outside the
        carried inventory considered here.
        """
        return self._require_recipe_catalog().recipes_for(
            item, aux_value, min_result_count, crafting_table=crafting_table, grid_size=grid_size,
        )

    async def wait_for_recipes(self, *, timeout: float = 15) -> tuple[Recipe, ...]:
        """Wait for the first CraftingData from BDS, which may be an empty catalog."""
        return await self._require_recipe_catalog().wait_loaded(timeout=timeout)

    async def craft_recipe_auto(
        self, recipe_id: str | int, destination_slot: int, *,
        additional_destination_slots: tuple[int, ...] = (),
        times: int = 1, timeout: float = 15,
    ):
        """Craft using the open player-inventory screen; return the BDS verdict.

        Open the inventory screen first with open_inventory_screen(). BDS 1.26.52
        rejects a recipe-book request without that active window.
        Craft one multi-result recipe with an empty personal
        grid and one distinct confirmed empty main inventory slot per result.
        """
        return await self._require_recipe_catalog(inventory_action=True).craft_auto(
            recipe_id, destination_slot, additional_destination_slots=additional_destination_slots,
            times=times, timeout=timeout,
        )

    async def set_recipe_book_settings(
        self, filtering: bool, inventory_layout: str = "DEFAULT", crafting_layout: str = "DEFAULT",
        left_tab: str = "NONE", right_tab: str = "NONE",
    ) -> None:
        """Send inventory options to BDS each time this is called."""
        packets = self.packets
        b = packets.protocol.binding
        if type(filtering) is not bool:
            raise TypeError("filtering must be bool")

        options = b.require_packet("SetPlayerInventoryOptionsPacket")
        await packets.send(options(inventory_options=b.InventoryOptions(
            filtering=filtering, layout_inv=_client_option(b.InventoryLayout, inventory_layout),
            layout_craft=_client_option(b.InventoryLayout, crafting_layout),
            left_inventory_tab=_client_option(b.InventoryLeftTabIndex, left_tab),
            right_inventory_tab=_client_option(b.InventoryRightTabIndex, right_tab),
        )))

    async def update_client_options(
        self, *, graphics_mode: str | None = None, filter_profanity: bool | None = None,
    ) -> None:
        """Report the supplied client options to BDS. None omits a field."""
        packets = self.packets
        session = self._session
        b = packets.protocol.binding
        if graphics_mode is None and filter_profanity is None:
            raise ValueError("provide graphics_mode or filter_profanity")
        if filter_profanity is not None and type(filter_profanity) is not bool:
            raise TypeError("filter_profanity must be bool or None")
        packet = b.require_packet("UpdateClientOptionsPacket")
        graphics = None if graphics_mode is None else _client_option(b.GraphicsMode, graphics_mode)
        options = packet(graphics_mode=graphics)
        if filter_profanity is not None:
            if not hasattr(options, "filter_profanity"):
                raise NotImplementedError("this protocol cannot report filter_profanity")
            options.filter_profanity = filter_profanity
        await packets.send(options)
        if self._session is session and session._end_state.result is None:
            current = session.submitted_client_settings
            session.submitted_client_settings = SubmittedClientSettings(
                current.locale,
                current.graphics_mode if graphics is None else graphics.name,
                current.filter_profanity if filter_profanity is None else filter_profanity,
            )

    async def stage_crafting_ingredient(self, source_slot: int, grid_slot: int = 28,
                                        amount: int = 1, *, timeout: float = 15,
                                        expected_window: ContainerWindow | None = None):
        """Place inventory material in the active 2x2 or workbench 3x3 grid.

        Supply the exact workbench window to reject a replacement before sending.
        """
        self._require_inventory_enabled()
        return await joined(self._live.recipes).stage_grid(
            source_slot, grid_slot, amount, timeout=timeout, expected_window=expected_window,
        )

    async def return_crafting_ingredient(self, grid_slot: int, destination_slot: int, amount: int = 1, *,
                                         timeout: float = 15, expected_window: ContainerWindow | None = None):
        """Return an observed grid ingredient to main inventory and return the BDS verdict.

        Supply the exact workbench window to reject a replacement before sending.
        """
        self._require_inventory_enabled()
        joined(self._live.recipes)
        if not 0 <= destination_slot < 36:
            raise ValueError("destination slot must be in the main inventory (0..35)")
        return await self._live.recipes.return_grid(
            grid_slot, destination_slot, amount, timeout=timeout, expected_window=expected_window,
        )

    async def craft_recipe_grid(self, recipe_id: str | int, destination_slot: int, *,
                                additional_destination_slots: tuple[int, ...] = (),
                                times: int = 1, timeout: float = 15,
                                expected_window: ContainerWindow | None = None):
        """Craft from observed grid inputs and return the matching BDS verdict.

        For one craft with multiple results in the personal inventory or a
        workbench, supply a distinct confirmed empty main inventory slot for
        each result, in the server's recipe order. Supply the exact workbench
        window to reject a replacement before sending.
        """
        return await self._require_recipe_catalog(inventory_action=True).craft_grid(
            recipe_id, destination_slot, additional_destination_slots=additional_destination_slots,
            times=times, timeout=timeout, expected_window=expected_window,
        )

    async def craft_recipe_grid_to_cursor(self, recipe_id: str | int, *, timeout: float = 15):
        """Craft one single-result recipe from observed inputs to the cursor.

        Open the personal inventory or a workbench in Survival. The cursor must
        be confirmed empty or hold a compatible stack with room for the whole
        result. Return the matching BDS item-stack verdict.
        """
        recipes = self._require_recipe_catalog(inventory_action=True)
        if self.game_mode != GameType.SURVIVAL:
            raise RuntimeError("crafting to the cursor requires Survival mode")
        return await recipes.craft_grid_to_cursor(recipe_id, timeout=timeout)
