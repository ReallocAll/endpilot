"""Public player entry point; game state delegates to the relevant feature."""

import asyncio
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial, wraps
from inspect import (
    getattr_static, isasyncgenfunction, isawaitable, iscoroutine, iscoroutinefunction, isfunction, signature,
)
from math import inf, isclose, isfinite
from re import Pattern, fullmatch
from typing import Any, Literal, cast
from uuid import UUID
from weakref import ref

from bedrock_protocol import CommandOutputPacket, GameType, GeneratorType, nbt, v898

from ._join_address import _parse_join_address
from ._join_failure import _note_join_cleanup_failure
from ._run_scope import current_run_scope
from .anvil import AnvilPreview
from .authentication import (
    BedrockCredentialProvider, DEFAULT_LOCALE, OfflineIdentity, SubmittedClientSettings, _OnlineIdentity,
    acquire_online_identity,
)
from .beds import BedObservation, Beds, PlayerRespawnPoint, _BedEvent
from .biome_data import BiomeDefinition
from .block_data import BlockCollisionBoxes
from .block_raycast import BlockRaycastResult, MiningFaceResult, _UNIT_BOX, _screen_ray_rotation
from .blocks import (
    Blocks, BlockChange, BlockEntityUpdate, BlockMatch, BlockObservation, BlockSearchResult, BlockState, BlockStateObservation,
    BlockUpdate, ColumnCoverage, ColumnCoverageEvent, ColumnCoverageInvalidated, DimensionBounds, MiningEvent,
    MiningAborted, MiningFaceUnavailable, MiningTarget, _mining_position, _prepare_block_palette,
)
from .books import BookEdit, BookSnapshot, Books
from .boss_bars import BossBar, BossBarEvent, BossBarEventKind, BossBars, BossBarsFactory, BossBarsHandler
from .chat import (
    ChatMatch, ChatMessage, ChatPatterns, DisplayMatch, IncomingChat, IncomingChatFactory, TextEvent,
    ManagedChatSigner, ManagedChatVerifier, TextPacketType, TextTranslations, _ChatSender,
)
from .client_clock import ClientClock
from .collection import (
    BlockCollection, BlockCollectionBatch, CollectionTargetQueue, CountedBlockCollection, MixedCollectionBatch, _BlockCollector,
)
from .collection_storage import CollectionStorage
from .commands import CommandCatalog, CommandCompletion, Commands
from .compression import (
    PacketConnection, SubmittedMovementInput, TeleportAcknowledgement, _SuppliedCallback, _SuppliedTransport,
    _current_supplied_callback,
)
from .containers import BrewingProgress, Containers, ContainerSlotChange, ContainerWindow, FurnaceProgress
from .creative_inventory import CreativeCatalog, CreativeClearResult, CreativeEntry, CreativeInventory
from .dimension_transition import DimensionTransition
from .enchanting import Enchanting, EnchantOption
from .entity_registry import EntityRegistrySnapshot
from .entities import (
    ActorEquipmentSnapshot, Entities, EntityActorEvent, EntityAttributeUpdate, EntityCriticalEffect,
    EntityCriticalEffectKind, EntityCursorResult, EntityEffectUpdate, EntityGeometry, EntityHealthEvent,
    EntityHealthEventKind, EntityLifecycleEvent,
    EntityMetadataUpdate, EntityMetadataValue, EntityMovement, EntityMovementUpdate, EntitySpawn, EntityState,
    EntitySwing, EntityVisibleEffectUpdate, ItemPickup, NavigationTarget,
    PlayerEquipmentSnapshot, PlayerListChange, PlayerListEntry, PlayerMembershipEvent, ShieldBlockEvent,
    VehicleLink, VehicleLinkChange,
)
from .expression import skin_packet
from .fishing import Fishing, FishingFactory, FishingHandler, FishingResult
from .forms import Forms
from .game_hp_estimate import (
    TntDamageEstimate, _estimate_sourceless_explosion_damage, _estimate_tnt_base_damage, _estimate_tnt_damage,
)
from .harvest import HarvestTool, HarvestToolChest, HarvestTools
from .inventory import (
    CursorObservation, EquipmentSlotChange, HeldItemSnapshot, HeldItemStack, Inventory, InventorySlotChange, _EquipmentSlot,
    _InventoryMoveNotSubmitted, _MAIN_INVENTORY_SIZE, _stack_snapshot,
)
from .item_registry import ItemRegistrySnapshot, _matches_2259_item_registry
from .item_use import ItemConsumption, ItemCooldownEvent, ItemUse
from .item_user_data import read_item_user_data
from .login import (
    JoinSession, SessionEnd, WorldStart, WorldStartDeclined, _PendingOnlineJoin, _SessionEndState,
    _await_join_cleanup, _close_after_failed_join, _validate_join,
)
from .movement import (
    BlockApproach, FlightResult, ForwardInput, Movement, MovementState, PositionObservation, PredictedLanding,
    PredictionStep, _Control, _NavigationEditResources,
)
from .navigation import (
    BlockPlacementGoal, NavigationEdit, NavigationEvent, NavigationGoal, NavigationObservation, NavigationPlan, NavigationResult, NavigationRules, NavigationStart, NearXZGoal,
    _DEFAULT_SUPPORT_BLOCKS, _block_placement_probe, _tower_top_probe,
)
from .passages import _PassageClickUnavailable, _PassageObservation, _observed_empty_passage_hand, _read_passage
from .placement import (
    BoatPlacementResult, EntityPlacementResult, PlacementResult, observe_entity_placement, observe_placement,
    WaterBucketFillResult, observe_water_bucket_fill,
)
from .player_state import (
    DeathEvent, ExperienceBalance, GlideBoostEvent, PlayerAbilities, PlayerEffect, PlayerState, PlayerVitals,
    _experience_balance,
)
from .qa import PacketTimeline
from .qa_terrain import _TerrainObserver
from .range_transfer import (
    RangeTransferResult, _click_window_slot, _drop_cursor_item, _is_survival_cursor_workstation,
    _organize_cursor, _quick_move_window_slot, _swap_window_slot_with_hotbar, _transfer_cursor,
)
from .recipes import Recipe, RecipeCatalogFactory, RecipeCatalogHandler, RecipeDeltaPlan, Recipes
from .recoverable_error import RecoverableError
from .resource_packs import PackDecisionHandler, ResourcePackIndex
from .scoreboard import Scoreboard, ScoreboardFactory, ScoreboardHandler, ScoreboardObserver, ScoreboardSnapshot
from .signs import SignEditor, SignObservation, SignSide, Signs
from .simulation import PlayerSimulationState
from .skin import PlayerSkinSnapshot, Skin
from .terrain_storage import TerrainColumnSnapshot, TerrainStorage, _TerrainWriter, _validate_column
from .titles import TitleEvent, TitleKind, Titles, TitlesFactory, TitlesHandler
from .trading import TradeManyResult, TradeOffers, Trading
from .transport import MessageTransport
from .protocol import DEFAULT_PROTOCOL, Protocol, RawPacket, _supports_feature
from .world_environment import Weather, WorldEnvironment, WorldRule, WorldSpawn, WorldTime
from .world_feedback import (
    BlockEvent, ParticleEvent, SoundEvent, SoundKind, WorldFeedback, WorldFeedbackFactory, WorldFeedbackHandler,
)


def _default_scoreboard(packets: PacketConnection, startup: tuple[RawPacket, ...]) -> ScoreboardHandler:
    return Scoreboard(packets, startup)


class _DefaultDisplayHandler:
    pass


_DEFAULT_DISPLAY_HANDLER = _DefaultDisplayHandler()


def _client_option(enum_type, name):
    if not isinstance(name, str) or name == "COUNT" or name not in enum_type.__members__:
        raise ValueError(f"{name!r} is not a {enum_type.__name__} option")
    return enum_type[name]


def _validate_plugin(plugin: object) -> None:
    if not callable(plugin):
        raise TypeError("plugin must be callable")
    while isinstance(plugin, partial):
        call = type(plugin).__call__
        if call is not partial.__call__:
            plugin = call
            break
        plugin = plugin.func
    call = getattr(type(plugin), "__call__", None)
    if any(iscoroutinefunction(target) or isasyncgenfunction(target) for target in (plugin, call)):
        raise TypeError("plugin must be synchronous")


@dataclass(slots=True, eq=False)
class _ConnectionAttempt:
    """Identity of the connection claim, including before a session exists."""

    clock: ClientClock
    supplied: _SuppliedTransport | None
    pending: _PendingOnlineJoin | None = None
    session: JoinSession | None = None
    close_complete: asyncio.Event | None = None
    close_result: asyncio.Future[None] | None = None
    close_task: asyncio.Task[None] | None = None


class Bot:
    def __init__(self, name: str = "EndPilot", protocol: int | None = DEFAULT_PROTOCOL, *,
                 input_source: Callable[[], ForwardInput] | None = None,
                 movement_prediction_enabled: bool = True,
                 on_input_sent: Callable[[int, int], None] | None = None,
                 auto_respawn: bool = False, skin: Skin | None = None,
                 inventory_enabled: bool = True,
                 load_builtin_handlers: bool = True,
                 chat_languages: Mapping[str, bytes] | None = None,
                 managed_chat_signer: ManagedChatSigner | None = None,
                 managed_chat_verifier: ManagedChatVerifier | None = None,
                 scoreboard_factory: ScoreboardFactory | None | _DefaultDisplayHandler = _DEFAULT_DISPLAY_HANDLER,
                 display_handlers: Mapping[str, bool | None | ScoreboardFactory | BossBarsFactory | TitlesFactory]
                 | None = None,
                 builtin_handlers: Mapping[
                     str, bool | None | ScoreboardFactory | BossBarsFactory | TitlesFactory | WorldFeedbackFactory
                     | IncomingChatFactory | FishingFactory | RecipeCatalogFactory,
                 ] | None = None,
                 offline_uuid: str | UUID | None = None,
                 offline_self_signed_id: str | UUID | None = None):
        """Create a bot with an optional classic skin for each login.

        Pass protocol=None to use the target's protocol advertisement at each join.
        Optionally supply forward input for the regular 50 ms movement clock.
        The synchronous source runs after the server provides a position. The
        clock keeps one monotonic schedule for the session and skips missed
        frames. After each successful scheduled send, the synchronous observer
        receives the client tick and monotonic nanoseconds. Explicit player
        actions use the same lock. Set movement_prediction_enabled=False to
        start each session with stationary input and server position updates.
        Supply local Bedrock .lang bytes by locale to render translated chat.
        Managed chat adapters must use an authorized Mojang Chat Service session.
        A custom IncomingChat factory owns its verification policy instead.
        Configure scoreboard, boss_bars, titles, world_feedback, chat, fishing, and recipe_catalog with builtin_handlers.
        True selects the built-in handler, False or None disables it, and a callable
        supplies a fresh handler for each connection. Set load_builtin_handlers=False
        to default unspecified handlers to disabled.
        The world_feedback factory borrows the connection and the default feedback
        handler for that session. Each name can be configured through one argument,
        including the existing display_handlers and scoreboard_factory arguments.
        Set inventory_enabled=False to join without personal inventory or item transactions.
        Supply offline_uuid and offline_self_signed_id together to keep an offline
        player UUID and self-signed device ID stable; the private key stays fresh.
        """
        if skin is not None and not isinstance(skin, Skin):
            raise TypeError("skin must be a Skin")
        if type(movement_prediction_enabled) is not bool:
            raise TypeError("movement_prediction_enabled must be bool")
        if not movement_prediction_enabled and input_source is not None:
            raise ValueError("disabled movement prediction cannot use a scheduled input source")
        if type(inventory_enabled) is not bool:
            raise TypeError("inventory_enabled must be bool")
        if type(load_builtin_handlers) is not bool:
            raise TypeError("load_builtin_handlers must be bool")
        if display_handlers is not None and not isinstance(display_handlers, Mapping):
            raise TypeError("display_handlers must be a mapping or None")
        options = {} if display_handlers is None else dict(display_handlers)
        for handler_name, option in options.items():
            if handler_name not in ("scoreboard", "boss_bars", "titles"):
                raise ValueError(f"unknown display handler {handler_name!r}")
            if option is not None and type(option) is not bool and not callable(option):
                raise TypeError(f"display_handlers[{handler_name!r}] must be True, False, None, or callable")
        if scoreboard_factory is not _DEFAULT_DISPLAY_HANDLER:
            if "scoreboard" in options:
                raise ValueError("scoreboard_factory and display_handlers['scoreboard'] overlap")
            if scoreboard_factory is not None and not callable(scoreboard_factory):
                raise TypeError("scoreboard_factory must be callable or None")
        if builtin_handlers is not None and not isinstance(builtin_handlers, Mapping):
            raise TypeError("builtin_handlers must be a mapping or None")
        if builtin_handlers is not None:
            for handler_name, option in builtin_handlers.items():
                if handler_name not in ("scoreboard", "boss_bars", "titles", "world_feedback", "chat", "fishing",
                                        "recipe_catalog"):
                    raise ValueError(f"unknown built-in handler {handler_name!r}")
                if option is not None and type(option) is not bool and not callable(option):
                    raise TypeError(f"builtin_handlers[{handler_name!r}] must be True, False, None, or callable")
                if handler_name in options:
                    raise ValueError(f"display_handlers[{handler_name!r}] and builtin_handlers[{handler_name!r}] overlap")
                if handler_name == "scoreboard" and scoreboard_factory is not _DEFAULT_DISPLAY_HANDLER:
                    raise ValueError("scoreboard_factory and builtin_handlers['scoreboard'] overlap")
                options[handler_name] = option
        scoreboard = (options.get("scoreboard", load_builtin_handlers) if scoreboard_factory is _DEFAULT_DISPLAY_HANDLER
                      else scoreboard_factory)
        boss_bars = options.get("boss_bars", load_builtin_handlers)
        titles = options.get("titles", load_builtin_handlers)
        feedback = options.get("world_feedback", load_builtin_handlers)
        chat = options.get("chat", load_builtin_handlers)
        fishing = options.get("fishing", load_builtin_handlers)
        recipe_catalog = options.get("recipe_catalog", load_builtin_handlers)
        self._skin = skin
        self._chat_languages = dict(chat_languages or {})
        self._managed_chat_signer = managed_chat_signer
        self._managed_chat_verifier = managed_chat_verifier
        self._offline_identity = OfflineIdentity(
            name, player_uuid=offline_uuid, self_signed_id=offline_self_signed_id,
        )
        self._auto_protocol = protocol is None
        self.protocol = Protocol(DEFAULT_PROTOCOL if protocol is None else protocol)
        self._auto_respawn = auto_respawn
        self._inventory_enabled = inventory_enabled
        self._initial_movement_prediction_enabled = movement_prediction_enabled
        self._plugins: dict[int, Callable[["Bot"], object]] = {}
        self._default_resource_pack_handler: PackDecisionHandler | None = None
        self._spawn_observers: dict[object, Callable[[Literal["initial", "respawn"]], None]] = {}
        self._input_source = input_source
        self._on_input_sent = on_input_sent
        self._attempt: _ConnectionAttempt | None = None
        self._closing_supplied: _SuppliedTransport | None = None
        self._closing_native: asyncio.Future[None] | None = None
        self._error_observers: dict[object, Callable[[RecoverableError], None]] = {}
        self._session_end_state: _SessionEndState | None = None
        self._session_end_observers: dict[object, Callable[[SessionEnd], None]] = {}
        self._movement: Movement | None = None
        self._owned_dry_session = None
        self._inventory: Inventory | None = None
        self._books: Books | None = None
        self._item_use: ItemUse | None = None
        self._containers: Containers | None = None
        self._creative: CreativeInventory | None = None
        self._enchanting: Enchanting | None = None
        self._blocks: Blocks | None = None
        self._placement_completion_observers: dict[object, tuple[Callable[[PlacementResult], None], bool]] = {}
        self._entity_placement_completion_observers: dict[
            object, tuple[Callable[[EntityPlacementResult], None], bool]
        ] = {}
        self._terrain: _TerrainObserver | None = None
        self._terrain_writer: _TerrainWriter | None = None
        self._beds: Beds | None = None
        self._block_collector: _BlockCollector | None = None
        self._boss_bars_factory = (_DEFAULT_DISPLAY_HANDLER if boss_bars is True
                                   else cast(BossBarsFactory, boss_bars) if callable(boss_bars) else None)
        self._boss_bars: BossBarsHandler | None = None
        self._forms: Forms | None = None
        self._harvest_tools: HarvestTools | None = None
        self._signs: Signs | None = None
        self._chat_factory: Literal[True] | IncomingChatFactory | None = (
            True if chat is True else cast(IncomingChatFactory, chat) if callable(chat) else None
        )
        self._chat: IncomingChat | None = None
        self._chat_sender: _ChatSender | None = None
        self._titles_factory = (_DEFAULT_DISPLAY_HANDLER if titles is True
                                else cast(TitlesFactory, titles) if callable(titles) else None)
        self._titles: TitlesHandler | None = None
        self._commands: Commands | None = None
        self._entities: Entities | None = None
        self._fishing_factory: Literal[True] | FishingFactory | None = (
            True if fishing is True else cast(FishingFactory, fishing) if callable(fishing) else None
        )
        self._fishing: FishingHandler | None = None
        self._default_fishing: Fishing | None = None
        self._player_state: PlayerState | None = None
        self._trading: Trading | None = None
        self._recipes: Recipes | None = None
        self._recipe_catalog_option: Literal[True] | RecipeCatalogFactory | None = (
            True if recipe_catalog is True else cast(RecipeCatalogFactory, recipe_catalog) if callable(recipe_catalog) else None
        )
        self._recipe_catalog_handler: RecipeCatalogHandler | None = None
        self._scoreboard_factory = (_default_scoreboard if scoreboard is True
                                    else cast(ScoreboardFactory, scoreboard) if callable(scoreboard) else None)
        self._scoreboard: ScoreboardHandler | None = None
        self._environment: WorldEnvironment | None = None
        self._feedback_factory: Literal[True] | WorldFeedbackFactory | None = (
            True if feedback is True else cast(WorldFeedbackFactory, feedback) if callable(feedback) else None
        )
        self._feedback: WorldFeedbackHandler | None = None
        self._default_feedback: WorldFeedback | None = None

    def load_plugin(self, plugin: Callable[["Bot"], object]) -> None:
        """Run a synchronous plugin on this Bot once, including before joining.

        Registration follows the callable's identity and survives reconnects.
        An exception or awaitable result removes the registration so the caller
        can retry. The plugin is responsible for cleanup of its own side effects.
        A returned awaitable stays under its creator's management.
        """
        _validate_plugin(plugin)
        self._load_plugin(plugin)

    def load_plugins(self, plugins: Iterable[Callable[["Bot"], object]]) -> None:
        """Validate the entire iterable, then load each plugin in iteration order.

        If installation fails, earlier successful registrations remain installed.
        """
        plugins = tuple(plugins)
        for plugin in plugins:
            _validate_plugin(plugin)
        for plugin in plugins:
            self._load_plugin(plugin)

    def has_plugin(self, plugin: object) -> bool:
        """Check whether this exact callable is installing or already installed."""
        registered = self._plugins.get(id(plugin))
        return registered is not None and registered is plugin

    def _load_plugin(self, plugin: Callable[["Bot"], object]) -> None:
        if self.has_plugin(plugin):
            return
        key = id(plugin)
        self._plugins[key] = plugin
        try:
            if isawaitable(plugin(self)):
                raise TypeError("plugin returned an awaitable")
        except BaseException:
            del self._plugins[key]
            raise

    @property
    def default_resource_pack_handler(self) -> PackDecisionHandler | None:
        """Return this Bot's resource-pack handler for joins without an explicit handler."""
        return self._default_resource_pack_handler

    @default_resource_pack_handler.setter
    def default_resource_pack_handler(self, handler: PackDecisionHandler | None) -> None:
        if handler is not None and not callable(handler):
            raise TypeError("default_resource_pack_handler must be callable or None")
        self._default_resource_pack_handler = handler

    @property
    def identity(self) -> OfflineIdentity | _OnlineIdentity:
        """Return the joined online identity or the configured offline identity."""
        session = self._session
        if session is not None and isinstance(session.identity, _OnlineIdentity):
            return session.identity
        return self._offline_identity

    @identity.setter
    def identity(self, identity: OfflineIdentity) -> None:
        self._offline_identity = identity

    async def join_nethernet(
        self, url: str, *, timeout: float = 30, server_key_sha256: str | None = None,
        timeline: PacketTimeline | None = None, chunk_radius: int = 8, locale: str = DEFAULT_LOCALE,
        load_screen: bool = True,
        retain_initial_chunks: bool = False, load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None,
        on_resource_packs: PackDecisionHandler | None = None,
        credential_provider: BedrockCredentialProvider | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
    ) -> None:
        """Join a server with optional online credentials.

        The provider completes account authorization before the network timeout starts.
        Subscribe immediately after joining to observe retained raw chunks. Set
        load_announced_terrain to request missing sections from server-announced columns.
        Pass terrain_storage to record the terrain this session receives.
        A synchronous on_world_start may decline the world before initialization.
        """
        await self._join_session(
            JoinSession.connect_nethernet,
            url, timeout=timeout, credential_provider=credential_provider,
            server_key_sha256=server_key_sha256, timeline=timeline,
            chunk_radius=chunk_radius, locale=locale, load_screen=load_screen,
            retain_initial_chunks=retain_initial_chunks,
            load_announced_terrain=load_announced_terrain,
            terrain_storage=terrain_storage,
            on_resource_packs=on_resource_packs, on_world_start=on_world_start,
        )

    async def join_raknet(
        self, host: str, port: int = 19132, *, timeout: float = 30, timeline: PacketTimeline | None = None,
        raknet_connection_timeout_ms: int | None = None,
        chunk_radius: int = 8, locale: str = DEFAULT_LOCALE, retain_initial_chunks: bool = False,
        load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None,
        on_resource_packs: PackDecisionHandler | None = None,
        credential_provider: BedrockCredentialProvider | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
    ) -> None:
        """Join a server with optional online credentials.

        The provider completes account authorization before the network timeout starts.
        raknet_connection_timeout_ms sets the native loss-detection threshold.
        Pass terrain_storage to record the terrain this session receives.
        A synchronous on_world_start may decline the world before initialization.
        """
        await self._join_session(
            JoinSession.connect_raknet, host, port, timeout=timeout, credential_provider=credential_provider,
            timeline=timeline, raknet_connection_timeout_ms=raknet_connection_timeout_ms,
            chunk_radius=chunk_radius, locale=locale, retain_initial_chunks=retain_initial_chunks,
            load_announced_terrain=load_announced_terrain,
            terrain_storage=terrain_storage,
            on_resource_packs=on_resource_packs, on_world_start=on_world_start,
        )

    async def join_address(
        self, address: str, *, timeout: float = 30, server_key_sha256: str | None = None,
        raknet_connection_timeout_ms: int | None = None,
        timeline: PacketTimeline | None = None, chunk_radius: int = 8, locale: str = DEFAULT_LOCALE,
        retain_initial_chunks: bool = False, load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None,
        on_resource_packs: PackDecisionHandler | None = None,
        credential_provider: BedrockCredentialProvider | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
    ) -> None:
        """Join an explicit server URL or select a transport for a bare host:port.

        Bare addresses try NetherNet over HTTPS, then HTTP, then RakNet, with a
        timeout for each candidate. A NetherNet server key pin limits selection
        to NetherNet. Once a transport opens, the bot uses it to log in and
        spawn. Account authorization precedes the first connection timeout.
        raknet_connection_timeout_ms applies when this join selects RakNet.
        Pass terrain_storage to record the terrain this session receives.
        A synchronous on_world_start may decline the world before initialization.
        """
        target = _parse_join_address(address)
        if server_key_sha256 is not None and (
            target.scheme == "raknet" or not isinstance(server_key_sha256, str)
            or fullmatch(r"[0-9a-f]{64}", server_key_sha256) is None
        ):
            raise ValueError("server_key_sha256 requires a NetherNet candidate and a lowercase SHA-256 digest")
        await self._join_session(
            JoinSession._connect_address, target, timeout=timeout, credential_provider=credential_provider,
            server_key_sha256=server_key_sha256, timeline=timeline, chunk_radius=chunk_radius, locale=locale,
            raknet_connection_timeout_ms=raknet_connection_timeout_ms,
            retain_initial_chunks=retain_initial_chunks, load_announced_terrain=load_announced_terrain,
            terrain_storage=terrain_storage,
            on_resource_packs=on_resource_packs, on_world_start=on_world_start,
        )

    async def join_transport(
        self, transport: MessageTransport, *, server_address: str, timeout: float = 30,
        timeline: PacketTimeline | None = None, chunk_radius: int = 8, locale: str = DEFAULT_LOCALE,
        load_screen: bool = True, retain_initial_chunks: bool = False, load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None, on_resource_packs: PackDecisionHandler | None = None,
        credential_provider: BedrockCredentialProvider | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
        experimental_dry_navigation: bool | None = None,
        _owned_dry_navigation: bool | None = None,
    ) -> None:
        """Join on one already-connected message transport and own it through teardown.

        Transfer ownership when this coroutine starts on an idle Bot and its
        synchronous validation succeeds. Keep the transport at the point before
        the first Bedrock message. The logical address is used verbatim in login.
        Credential acquisition precedes the game handshake deadline.
        Experimental dry navigation is opt-in (default off), for an explicit
        offline protocol 2225 test session. It does not confirm arrival.
        """
        for flag in (experimental_dry_navigation, _owned_dry_navigation):
            if flag is not None and type(flag) is not bool:
                raise TypeError("experimental dry navigation flag must be a bool")
        if (experimental_dry_navigation is not None and _owned_dry_navigation is not None
                and experimental_dry_navigation != _owned_dry_navigation):
            raise ValueError("conflicting experimental dry navigation flags")
        owned_dry = (experimental_dry_navigation if experimental_dry_navigation is not None
                     else bool(_owned_dry_navigation))
        if owned_dry and (
                self._auto_protocol or self.protocol.number != 2225 or self._input_source is not None
                or self._on_input_sent is not None or self._auto_respawn or credential_provider is not None
                or terrain_storage is not None or load_announced_terrain):
            raise ValueError("owned dry navigation needs an explicit ordinary offline p2225 test session")
        if not isinstance(server_address, str):
            raise TypeError("server_address must be a string")
        if not server_address:
            raise ValueError("server_address must not be empty")
        if not all(callable(getattr(transport, method, None)) for method in ("send", "recv", "close")):
            raise TypeError("transport must provide send, recv, and close")
        await self._join_session(
            JoinSession._connect_supplied_transport, server_address, timeout=timeout,
            credential_provider=credential_provider, timeline=timeline, chunk_radius=chunk_radius, locale=locale,
            load_screen=load_screen, retain_initial_chunks=retain_initial_chunks,
            load_announced_terrain=load_announced_terrain, terrain_storage=terrain_storage,
            on_resource_packs=on_resource_packs, on_world_start=on_world_start,
            _supplied_transport=transport, _owned_dry_navigation=owned_dry,
        )

    @property
    def reported_server_version(self) -> str | None:
        """Return the server version string from StartGame in the active joined session.

        An empty string or the absence of an active joined session yields None.
        """
        session = self._session
        state = self._get_session_end_state()
        if session is None or state is None or state.result is not None:
            return None
        return session.reported_server_version

    @property
    def submitted_client_settings(self) -> SubmittedClientSettings | None:
        """Return an immutable snapshot of the active session's client declarations."""
        session = self._session
        state = self._get_session_end_state()
        if session is None or state is None or state.result is not None:
            return None
        return session.submitted_client_settings

    @property
    def resource_pack_index(self) -> ResourcePackIndex | None:
        """Return the resource-pack index of the joined session, or None while offline."""
        session = self._session
        return None if session is None else session.resource_pack_index

    @property
    def item_registry(self) -> ItemRegistrySnapshot | None:
        """Return the active session's observed item registry, or None when unavailable."""
        session = self._session
        return None if session is None else session.item_registry

    @property
    def entity_registry(self) -> EntityRegistrySnapshot | None:
        """Return the active session's latest entity type advertisement, if received."""
        session = self._session
        return None if session is None or self.session_end is not None else session.entity_registry

    @property
    def biome_definitions(self) -> Mapping[str, BiomeDefinition] | None:
        """Return the current session's read-only biome definitions by advertised name."""
        session = self._session
        return None if session is None or self.session_end is not None else session.biome_definitions

    @property
    def _session(self) -> JoinSession | None:
        attempt = self._attempt
        return None if attempt is None else attempt.session

    async def _join_session(
        self, connect, *endpoint, timeout: float, credential_provider: BedrockCredentialProvider | None,
        chunk_radius: int, locale: str, load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None,
        on_resource_packs: PackDecisionHandler | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
        raknet_connection_timeout_ms: int | None = None,
        _supplied_transport: MessageTransport | None = None, **kwargs,
    ) -> None:
        if self._attempt is not None:
            raise RuntimeError("player is already connecting or connected")
        if terrain_storage is not None and not isinstance(terrain_storage, TerrainStorage):
            raise TypeError("terrain_storage must be a TerrainStorage")
        if raknet_connection_timeout_ms is not None:
            if type(raknet_connection_timeout_ms) is not int or not 1 <= raknet_connection_timeout_ms < 2**32:
                raise ValueError("raknet_connection_timeout_ms must be an integer in 1..4294967295")
            kwargs["raknet_connection_timeout_ms"] = raknet_connection_timeout_ms
        protocol = None if self._auto_protocol else self.protocol
        _validate_join(protocol, chunk_radius, locale, timeout, online=credential_provider is not None)
        if on_resource_packs is None:
            on_resource_packs = self.default_resource_pack_handler
        self._session_end_state = None
        clock = ClientClock()
        supplied = None if _supplied_transport is None else _SuppliedTransport(self, _supplied_transport)
        attempt = self._attempt = _ConnectionAttempt(clock, supplied)
        self._closing_supplied = None
        self._closing_native = None
        if supplied is not None:
            kwargs["_supplied"] = supplied
        start_complete = asyncio.Event()
        custom_scoreboard = self._scoreboard_factory is not None and self._scoreboard_factory is not _default_scoreboard
        custom_boss_bars = callable(self._boss_bars_factory)
        custom_titles = callable(self._titles_factory)
        custom_feedback = callable(self._feedback_factory)
        custom_chat = callable(self._chat_factory)
        custom_recipe_catalog = callable(self._recipe_catalog_option)
        if self._recipe_catalog_option is None:
            kwargs["_retain_recipe_catalog"] = False
        if self._boss_bars_factory is not _DEFAULT_DISPLAY_HANDLER:
            kwargs["_raw_boss_bars"] = True

        if on_world_start is not None:
            caller = asyncio.current_task()
            cancellations = caller.cancelling() if caller is not None else 0

            async def admit_world(world: WorldStart) -> None:
                decision = on_world_start(world)
                if decision is False:
                    raise WorldStartDeclined("world start declined by on_world_start")
                if decision is not None and decision is not True:
                    if iscoroutine(decision):
                        decision.close()
                    raise TypeError("on_world_start must synchronously return None, True, or False")
                # Observe cancellation before sending any response, even for a buffered spawn.
                await asyncio.sleep(0)
                if caller is not None and caller.cancelling() > cancellations:
                    raise asyncio.CancelledError
                if self._attempt is not attempt:
                    raise ConnectionError("player closed while joining")

            kwargs["on_world_start"] = admit_world

        async def connect_and_start() -> JoinSession:
            identity = self._offline_identity
            if credential_provider is not None:
                if supplied is None:
                    identity = await acquire_online_identity(credential_provider)
                else:
                    with supplied.callback("credentials"):
                        identity = await acquire_online_identity(credential_provider)
                if self._attempt is not attempt:
                    raise ConnectionError("player closed while joining")
            if self._skin is not None:
                identity = identity._with_skin(self._skin)
            if protocol is not None and protocol.number in (2225, 2259):
                # Prepare local block state lookups before the session starts.
                await _prepare_block_palette(protocol=protocol.number)
                if self._attempt is not attempt:
                    raise ConnectionError("player closed while joining")
            session = await connect(
                *endpoint, identity, protocol, timeout, clock=clock, chunk_radius=chunk_radius, locale=locale,
                on_resource_packs=on_resource_packs, **kwargs,
            )
            if self._attempt is not attempt:
                error = ConnectionError("player closed while joining")
                await _close_after_failed_join(session, error, "session cleanup after invalidated join")
                raise error
            try:
                session.packets._defer_receiving_until(start_complete)
                self._start_session(session, locale=locale, load_announced_terrain=load_announced_terrain,
                                    terrain_storage=terrain_storage)
                if ((custom_scoreboard or custom_boss_bars or custom_titles or custom_feedback or custom_chat
                     or custom_recipe_catalog)
                        and self._attempt is attempt):
                    # Let a cancellation or close queued by the factory run before publishing spawn.
                    await asyncio.sleep(0)
            except BaseException as error:
                if self._attempt is attempt and attempt.session is session:
                    if supplied is None:
                        await _close_after_failed_join(self, error, "session cleanup after failed join")
                    else:
                        self._begin_supplied_close(attempt, None)
                elif self._attempt is attempt:
                    await _close_after_failed_join(session, error, "session cleanup after failed join")
                raise
            if self._attempt is not attempt:
                raise ConnectionError("player closed while joining")
            return session

        def finish_join(session: JoinSession) -> None:
            if self._attempt is not attempt:
                raise ConnectionError("player closed while joining")
            if self._auto_protocol:
                self.protocol = session.packets.protocol
            self._session_end_state = session._end_state
            if session.spawned:
                if self._owned_dry_session is not None:
                    self._publish_spawn("initial")
                else:
                    self._player_state._start_spawn_observation(self._publish_spawn)
            if self._session_end_state is session._end_state:
                session._set_session_end_observer(self._publish_session_end)
            if self._attempt is attempt:
                start_complete.set()

        retired = False
        try:
            pending = attempt.pending = _PendingOnlineJoin()
            kwargs["_online_join"] = pending

            async def retire_join(error: BaseException, activity: str) -> None:
                if supplied is not None:
                    if self._attempt is attempt and supplied.completion is None:
                        self._begin_supplied_close(attempt, None)
                    if supplied.completion is not None:
                        try:
                            await _await_join_cleanup(supplied.completion)
                        except BaseException as cleanup_error:
                            _note_join_cleanup_failure(error, cleanup_error, activity)
                elif self._attempt is attempt:
                    await _close_after_failed_join(self, error, activity)
                elif attempt.close_complete is not None:
                    await attempt.close_complete.wait()

            async def cancel_join(error: asyncio.CancelledError) -> None:
                if supplied is not None:
                    # The active transport may need to close before its I/O can return.
                    await retire_join(error, "session cleanup after cancelled join")
                elif not task.done():
                    close_complete = attempt.close_complete
                    if not task.cancelling() and (close_complete is None or close_complete.is_set()):
                        clock.stop()
                        task.cancel()
                    await asyncio.wait((task,))
                try:
                    task.result()
                except BaseException as stopped:
                    for note in getattr(stopped, "__notes__", ()):
                        error.add_note(note)
                if supplied is None:
                    await retire_join(error, "session cleanup after cancelled join")

            try:
                start = connect_and_start()
                try:
                    task = pending.task = asyncio.create_task(start)
                except BaseException:
                    start.close()
                    raise
                try:
                    # Waiting independently lets close and caller cancellation share one cancellation.
                    await asyncio.wait((task,))
                except asyncio.CancelledError as error:
                    await _await_join_cleanup(cancel_join(error))
                    retired = True
                    raise
                session = task.result()
            finally:
                if supplied is None:
                    attempt.pending = None
            if self._attempt is not attempt:
                raise ConnectionError("player closed while joining")
            attempt.pending = None
            finish_join(session)
        except BaseException as error:
            if supplied is not None and not retired:
                await _await_join_cleanup(retire_join(error, "connected transport cleanup after failed join"))
            if self._attempt is attempt:
                self._attempt = None
            clock.stop()
            raise

    def _start_terrain_loading(self) -> None:
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        if self._terrain is None:
            self._terrain = _TerrainObserver(self._blocks)

    def _create_builtin_handler[
        Handler: (ScoreboardHandler, BossBarsHandler, TitlesHandler, WorldFeedbackHandler, IncomingChat, FishingHandler,
                  RecipeCatalogHandler)
    ](
        self, session: JoinSession, create: Callable[[], Handler], name: str, *,
        borrowed_default: WorldFeedback | Fishing | None = None,
    ) -> Handler:
        attempt = self._attempt
        # A factory can close the Bot reentrantly and then return a detached handler.
        owned = (self._scoreboard, self._boss_bars, self._titles)
        other_owned = (self._feedback, self._default_feedback, self._chat, self._fishing, self._default_fishing,
                       self._recipe_catalog_handler)
        method_names = {
            "scoreboard": ("snapshot", "subscribe"),
            "boss_bars": ("snapshot", "wait_for_event"),
            "titles": ("subscribe", "wait_for_event"),
            "world_feedback": (
                "wait_for_sound", "subscribe_sound", "wait_for_particle", "subscribe_particle",
                "wait_for_block_event", "subscribe_block_events",
            ),
            "chat": ("project_text", "project_command_entry"),
            "fishing": ("cast", "wait_for_bite", "reel", "cancel", "fish"),
            "recipe_catalog": (),
        }[name]
        if name == "recipe_catalog":
            required_methods = "close"
        elif name in ("world_feedback", "fishing"):
            required_methods = f"{', '.join(method_names)}, and close"
        else:
            first, extra = method_names
            required_methods = f"{first}, close, and {extra}"
        message = (f"{name}_factory must synchronously return a {name.replace('_', ' ')} handler "
                   f"with callable {required_methods}")
        if name == "chat":
            message = ("chat_factory must synchronously return an open IncomingChat for this connection "
                       "with callable project_text, project_command_entry, and close")
        if name == "fishing":
            message = ("fishing_factory must synchronously return a live fishing handler for this connection "
                       f"with a hook attribute and callable {required_methods}")

        def synchronous(method):
            return callable(method) and not any(
                iscoroutinefunction(target) or isasyncgenfunction(target)
                for target in (method, getattr(type(method), "__call__", None))
            )

        close = None
        try:
            handler = create()
            if handler is not None:
                if any(handler is component for component in other_owned):
                    raise TypeError("built-in factories must return independent handlers")
                if any(handler is component for component in owned):
                    label = "display" if name in ("scoreboard", "boss_bars", "titles") else "built-in"
                    raise TypeError(f"{label} factories must return independent handlers")
            try:
                closer = getattr(handler, "close", None)
                valid_close = synchronous(closer)
                foreign_chat = (name == "chat" and isinstance(handler, IncomingChat)
                                and handler.packets is not session.packets)
                foreign_fishing = isinstance(handler, Fishing) and handler.packets is not session.packets
                if valid_close and handler is not borrowed_default and not (foreign_chat or foreign_fishing):
                    close = closer
                methods = tuple(getattr(handler, method_name, None) for method_name in method_names)
                if name == "fishing":
                    getattr_static(handler, "hook")
            except Exception as lookup_error:
                raise TypeError(message) from lookup_error
            if (handler is None or isawaitable(handler) or not valid_close
                    or not all(callable(method) for method in methods)
                    or foreign_fishing
                    or isinstance(handler, Fishing) and handler._session_ended()
                    or name == "titles" and not synchronous(methods[0])
                    or name == "world_feedback" and not all(synchronous(method) for method in methods[1::2])
                    or name == "chat" and (
                        not isinstance(handler, IncomingChat) or foreign_chat or handler._subscriptions_closed
                        or not all(synchronous(method) for method in methods)
                    )):
                raise TypeError(message)
            if attempt is None or self._attempt is not attempt or attempt.session is not session:
                raise ConnectionError("player closed while joining")
        except BaseException as error:
            # The default is still local until the replacement has been validated.
            for closer in (close, None if borrowed_default is None else borrowed_default.close):
                if closer is None:
                    continue
                try:
                    closer()
                except BaseException as cleanup_error:
                    _note_join_cleanup_failure(error, cleanup_error, f"{name} cleanup after failed handoff")
            raise
        return handler

    def _start_session(self, session: JoinSession, *, locale: str = DEFAULT_LOCALE, load_announced_terrain: bool = False,
                       terrain_storage: TerrainStorage | None = None) -> None:
        attempt = self._attempt
        assert attempt is not None
        attempt.session = session
        if terrain_storage is not None:
            self._terrain_writer = terrain_storage._bind(session.packets.protocol.number)
        identity = session.identity
        xuid = identity._xuid if isinstance(identity, _OnlineIdentity) else ""
        session._observe_session_end()
        session.observe_chunk_radius()

        bot_ref, session_ref = ref(self), ref(session)

        def publish_error(error: RecoverableError) -> None:
            bot, source_session = bot_ref(), session_ref()
            if bot is not None and source_session is not None:
                bot._publish_error(source_session, error)

        self._entities = Entities(
            session.packets, item_names=session.item_names if session.item_registry is None else None,
            own_runtime_id=session.player_id, own_entity_id=session.player_unique_id, own_uuid=session.player_uuid,
        )
        # Capture the player state assembled later for this session.
        player_state: PlayerState | None = None
        creative: CreativeInventory | None = None
        self._movement = Movement(
            session.packets, session.player_id,
            input_source=self._input_source, on_input_sent=self._on_input_sent, clock=session.clock,
            prediction_enabled=self._initial_movement_prediction_enabled,
            movement_speed=session.movement_speed, entities=self._entities, _dimensions=session._dimensions,
            _gap_jump_allowed=lambda: player_state is not None and player_state._gap_jump_allowed(),
            _speed_effect_walk_allowed=lambda speed: player_state is not None and player_state._speed_effect_walk_allowed(speed),
            _jump_boost_level=lambda: None if player_state is None else player_state._jump_boost_level(),
            _ascent_jump_boost=lambda: 0 if player_state is None else player_state._ascent_jump_boost(),
            _navigation_air_supply=lambda: None if player_state is None else player_state.air_supply,
            _navigation_hunger=lambda: None if player_state is None else player_state.hunger,
            _prediction_flying=lambda: player_state is not None and (
                player_state._observed_flying is True or player_state._submitted_flying is True
            ),
            _on_input_clock_failure=session._stop_clock_after_input_failure,
        )
        self._movement._bind_player_input()
        if session._owned_dry_capture is not None:
            from ._navigation_owned_session import OwnedDrySession
            self._owned_dry_session = OwnedDrySession(session, session._owned_dry_capture, self._movement)
        # Install the dimension hook and action guard before starting PLAY.
        reader = session._start_play_reader()
        if self._owned_dry_session is not None:
            self._owned_dry_session.bind_reader(reader)
        if self._inventory_enabled:
            self._inventory = Inventory(
                session.packets, session.player_id,
                game_mode_generation=lambda: None if creative is None else creative._game_mode_generation,
            )
            for raw in session.inventory_packets:
                self._inventory._on_packet(raw)
            self._books = Books(self._inventory, session.item_names, identity.name, _xuid=xuid)
        self._item_use = ItemUse(session.packets, self._movement, self._inventory, session.player_id,
                                 initial_packets=session.item_use_packets)
        session.item_use_packets.clear()
        self._blocks = Blocks(
            session.packets, self._movement, self._inventory,
            hashed_runtime_ids=session.block_network_ids_are_hashes,
            custom_blocks=session.has_custom_blocks,
            _verified_vanilla_palette_protocol=session._verified_vanilla_palette_protocol,
            dimension_id=session.dimension_id,
            player_game_type=session.player_game_type, player_unique_id=session.player_unique_id,
            _publish_error=publish_error,
            _terrain_storage=self._terrain_writer,
        )
        self._movement._predicted_jump_blocks = self._blocks
        if self._inventory is not None:
            self._containers = Containers(
                session.packets, self._movement, self._inventory, entities=self._entities, blocks=self._blocks,
                item_names=session.item_names,
            )
        def observe_game_mode(mode):
            if player_state is not None:
                player_state._observe_game_mode(mode)

        creative = self._creative = CreativeInventory(
            session.packets, self._inventory, self._containers, session.player_unique_id,
            session.item_names, session.creative_packets, on_game_mode=observe_game_mode,
        )
        self._blocks._game_mode = lambda: creative.game_mode
        self._entities._game_mode = self._blocks._game_mode
        session.creative_packets.clear()
        if self._inventory is not None:
            self._enchanting = Enchanting(
                session.packets, self._containers, self._inventory,
                session.item_names, game_mode=lambda: creative.game_mode,
            )
        self._beds = Beds(session.packets, self._blocks, self._movement, self._inventory,
                          session.player_id, session.bed_packets)
        session.bed_packets.clear()
        boss_bars_factory = self._boss_bars_factory
        if boss_bars_factory is _DEFAULT_DISPLAY_HANDLER:
            self._boss_bars = BossBars(session.packets, session.boss_bar_packets)
        elif callable(boss_bars_factory):
            self._boss_bars = self._create_builtin_handler(
                session, partial(boss_bars_factory, session.packets, tuple(session.boss_bar_raw_packets)), "boss_bars",
            )
        session.boss_bar_packets.clear()
        session.boss_bar_raw_packets.clear()
        self._forms = Forms(session.packets, session.form_packets)
        session.form_packets.clear()
        if self._inventory is not None:
            self._harvest_tools = HarvestTools(
                self._blocks, self._inventory, self._containers, session.item_names,
                ordinary_mining=self._ordinary_mining_effect, ordinary_mining_effects=self._ordinary_mining_effects,
            )
        self._signs = Signs(session.packets, self._blocks, self._movement, self._inventory, session.player_id)
        self._chat_sender = _ChatSender(
            session.packets, identity.name, _xuid=xuid, managed_chat_enabled=session.managed_chat_enabled,
            managed_chat_signer=self._managed_chat_signer,
        )
        chat_factory = self._chat_factory
        if chat_factory is not None:
            pack_index = session.resource_pack_index
            base_language = self._chat_languages.get(locale)
            translations = None
            if base_language is not None or pack_index is not None and f"texts/{locale}.lang" in pack_index.resources:
                translations = TextTranslations.from_lang(locale=locale, vanilla_lang=base_language or b"",
                                                           resource_pack_index=pack_index)
            if chat_factory is True:
                self._chat = IncomingChat(
                    session.packets, resource_pack_index=pack_index, translations=translations,
                    managed_chat_verifier=self._managed_chat_verifier,
                )
            else:
                self._chat = self._create_builtin_handler(
                    session, partial(chat_factory, session.packets, resource_pack_index=pack_index,
                                     translations=translations), "chat",
                )
            self._chat._start()
        titles_factory = self._titles_factory
        if titles_factory is _DEFAULT_DISPLAY_HANDLER:
            self._titles = Titles(session.packets, session._end_state, _publish_error=publish_error)
        elif callable(titles_factory):
            self._titles = self._create_builtin_handler(session, partial(titles_factory, session.packets), "titles")
        self._commands = Commands(
            session.packets, session.identity.uuid, session.player_unique_id,
            initial_catalog_packets=session.command_catalog_packets,
            initial_commands_enabled=session.commands_enabled,
            _on_chat_output=None if self._chat is None else self._chat._on_command_output,
        )
        session.command_catalog_packets.clear()
        self._commands.start()
        if self._harvest_tools is not None:
            self._block_collector = _BlockCollector(
                self._blocks, self._movement, self._entities, self._harvest_tools,
            )

        def replay_game_mode(packet):
            creative._apply(packet)
            return creative.game_mode

        def glide_boost_tick() -> int | None:
            if (session._dimensions.active is not None or session._end_state.result is not None
                    or session.packets._reader_end_result()[0]):
                return None
            return session.clock._tick_if_open()

        player_state = self._player_state = PlayerState(
            session.packets, session.player_id, unique_id=session.player_unique_id,
            auto_respawn=self._auto_respawn, initial_packets=session.player_state_packets,
            replay_game_mode=replay_game_mode,
            glide_boost_tick=glide_boost_tick if session.spawned and session.packets.protocol.number == 2225 else None,
            _on_observed_flight=self._movement._invalidate_prediction_pose,
        )
        for raw in session.movement_packets:
            self._movement._on_packet(raw, startup=True)
        dimension_packet_id = session.packets.protocol.binding.ChangeDimensionPacket.ID
        initial_grid_packets = (None if not self._inventory_enabled
                                or any(raw.packet_id == dimension_packet_id for raw in session.movement_packets)
                                else session.inventory_packets)
        player_state._replay_collision_size(session.movement_packets)
        session.movement_packets.clear()
        session.player_state_packets.clear()
        self._environment = WorldEnvironment(session.packets, session.environment_packets)
        session.environment_packets.clear()
        feedback_factory = self._feedback_factory
        if feedback_factory is not None:
            default_feedback = WorldFeedback(session.packets, self._blocks, session._end_state)
            if feedback_factory is True:
                self._feedback = default_feedback
            else:
                self._feedback = self._create_builtin_handler(
                    session, partial(feedback_factory, session.packets, default_feedback), "world_feedback",
                    borrowed_default=default_feedback,
                )
                if self._feedback is not default_feedback:
                    self._default_feedback = default_feedback
        recipe_catalog_option = self._recipe_catalog_option
        observe_recipe_catalog = recipe_catalog_option is True
        if observe_recipe_catalog or self._inventory_enabled:
            self._recipes = Recipes(
                session.packets, session.item_names, session.crafting_data_packets if observe_recipe_catalog else (),
                inventory=self._inventory, containers=self._containers, environment=self._environment,
                vanilla_recipe_tags=(session.vanilla_recipe_tags and (
                    session.packets.protocol.number != 2259 or _matches_2259_item_registry(session.item_names)
                )), initial_inventory_packets=initial_grid_packets,
                game_mode_generation=lambda: creative._game_mode_generation,
                _observe_inventory=self._inventory_enabled, _observe_catalog=observe_recipe_catalog,
            )
        if callable(recipe_catalog_option):
            self._recipe_catalog_handler = self._create_builtin_handler(
                session, partial(recipe_catalog_option, session.packets, tuple(session.crafting_data_packets)),
                "recipe_catalog",
            )
        session.crafting_data_packets.clear()
        session.inventory_packets.clear()
        scoreboard_factory = self._scoreboard_factory
        if scoreboard_factory is not None:
            self._scoreboard = self._create_builtin_handler(
                session, partial(scoreboard_factory, session.packets, tuple(session.scoreboard_packets)), "scoreboard",
            )
        session.scoreboard_packets.clear()

        def block_id_mode() -> Literal["hashed", "sequential"] | None:
            if not session.spawned or session.packets.protocol.number != 2225:
                return None
            if session.block_network_ids_are_hashes:
                return "hashed"
            # Login treats an unverified sequential palette as custom.
            return None if session.has_custom_blocks else "sequential"

        if self._inventory is not None:
            self._trading = Trading(
                session.packets, self._entities, self._movement, self._inventory, self._containers,
                item_names=session.item_names, block_id_mode=block_id_mode,
            )
        self._entities.start()
        for raw in session.entity_packets:
            self._entities._on_packet(raw, startup=True)
            if self._harvest_tools is not None:
                self._harvest_tools._observe_mining_packet(raw, startup=True)
        session.entity_packets.clear()
        fishing_factory = self._fishing_factory
        if fishing_factory is not None:
            default_fishing = Fishing(self._entities, self._item_use, session.item_names, session.player_unique_id)
            if fishing_factory is True:
                self._fishing = default_fishing
            else:
                self._fishing = self._create_builtin_handler(
                    session, partial(fishing_factory, session.packets, default_fishing), "fishing",
                    borrowed_default=default_fishing,
                )
                if self._fishing is not default_fishing:
                    self._default_fishing = default_fishing
        self._blocks.start(
            observe_block_entity=self._signs._on_block_entity,
            replayed_dimension_packets=session.replayed_dimension_packets,
        )
        session.replayed_dimension_packets.clear()
        self._signs.start()
        if load_announced_terrain:
            self._start_terrain_loading()
        # Prime the block cache in wire order without replaying raw history.
        terrain_observers = (self._blocks._on_packet,)
        for raw in session.terrain_packets:
            PacketConnection._notify(terrain_observers, raw)
        session.terrain_packets.clear()
        if self._session is not session:
            return  # The caller reports the invalidated join.
        session.packets.subscribe_reader_end(session._dimensions.close)
        self._movement.start(_reader=reader)
        if self._harvest_tools is not None:
            self._harvest_tools.start()

    @property
    def active_dimension_change(self) -> DimensionTransition | None:
        """Return the local player's current server-directed dimension transition, if any."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return self._session._dimensions.active

    @property
    def is_changing_dimension(self) -> bool:
        """Whether the local player is in a server-directed dimension transition."""
        return self.active_dimension_change is not None

    async def wait_for_dimension_change(self, *, timeout: float | None = 15) -> DimensionTransition:
        """Wait for the current or next transition to complete its loading exchange."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return await self._session._dimensions.wait(timeout)

    def subscribe_dimension_changes(self, callback: Callable[[DimensionTransition], None]) -> Callable[[], None]:
        """Observe completed local player dimension changes in the joined session.

        The synchronous callback receives the immutable transition after the
        client's acknowledgment has been sent. Register again after reconnecting.
        The returned function unsubscribes and can be called repeatedly.
        """
        session = self._session
        state = self._get_session_end_state()
        if session is None or state is None:
            raise RuntimeError("player has not joined")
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
        if self._boss_bars is not None:
            return self._boss_bars
        session = self._session
        if self._boss_bars_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("boss bars are disabled")
        raise RuntimeError("player has not joined")

    def get_pending_form(self, form_id: int | RawPacket | None = None) -> dict | None:
        """Return an independent snapshot by ID, by the received raw request, or for the latest form."""
        if self._forms is None:
            raise RuntimeError("player has not joined")
        return self._forms.get_pending(form_id)

    async def answer_form(self, response: Any, form_id: int | RawPacket | None = None) -> None:
        """Submit a typed answer by ID, by the received raw request, or to the latest pending form."""
        if self._forms is None:
            raise RuntimeError("player has not joined")
        await self._forms.answer(response, form_id)

    async def close_form(self, reason: str = "USER_CLOSED", form_id: int | RawPacket | None = None) -> None:
        """Submit a cancellation by ID, by the received raw request, or to the latest pending form."""
        if self._forms is None:
            raise RuntimeError("player has not joined")
        await self._forms.dismiss(reason, form_id)

    @property
    def scoreboard(self) -> ScoreboardSnapshot:
        """Take an independent snapshot of this session's observed scoreboard."""
        return self._require_scoreboard().snapshot()

    def subscribe_scoreboard(self, callback: ScoreboardObserver) -> Callable[[], None]:
        """Observe future scoreboard changes in this session and return an unsubscribe function.

        After applying a packet, call the synchronous callback with its ordered
        tuple of changes. The changes retain intermediate values within the packet.
        A batch goes to the observers registered when its delivery begins. Any
        subscription changes made by a callback take effect with the next batch.
        """
        return self._require_scoreboard().subscribe(callback)

    def _require_scoreboard(self) -> ScoreboardHandler:
        scoreboard = self._scoreboard
        if scoreboard is not None:
            return scoreboard
        session = self._session
        if self._scoreboard_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("scoreboard is disabled")
        raise RuntimeError("player has not joined")

    @property
    def world_time(self) -> WorldTime:
        """Return the latest server-observed world time and named clocks."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return self._environment.time()

    @property
    def weather(self) -> Weather:
        """Return the weather state announced by the server for this world."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return self._environment.weather

    @property
    def world_rules(self) -> tuple[WorldRule, ...]:
        """Return the last announced values and edit flags for known world rules."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return self._environment.rules()

    @property
    def invisible_armor_enabled(self) -> bool | None:
        """Last advertised invisibleArmor game rule, not the player's armor state."""
        if (not _supports_feature(self.protocol.number, "armor_visibility_request")
                or self._environment is None or self.session_end is not None):
            return None
        return next((rule.value for rule in self.world_rules
                     if rule.name.lower() == "invisiblearmor" and type(rule.value) is bool), None)

    @property
    def armor_hidden(self) -> bool | None:
        """Last server-observed armor-hidden flag, not rendered appearance."""
        if self._player_state is None or self.session_end is not None:
            return None
        return self._player_state.armor_hidden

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
        environment = self._environment
        return None if environment is None else environment.difficulty

    @property
    def world_hardcore(self) -> bool | None:
        """Return this session's advertised hardcore setting, if known."""
        environment = self._environment
        return None if environment is None else environment.hardcore

    @property
    def advertised_world_generator(self) -> GeneratorType | int | None:
        """Return the generator declared at login, or None without an active session."""
        environment = self._environment
        if environment is None or self.session_end is not None:
            return None
        return environment.advertised_generator

    @property
    def world_spawn(self) -> WorldSpawn | None:
        """Return this session's latest public spawn advertisement, if known."""
        environment = self._environment
        return None if environment is None else environment.world_spawn

    def subscribe_world_spawn_changes(self, callback: Callable[[WorldSpawn], None]) -> Callable[[], None]:
        """Observe public spawn changes advertised to the currently joined session.

        A synchronous callback receives the new immutable WorldSpawn after world_spawn
        is updated by a WORLD_SPAWN packet. The initial value is available in world_spawn.
        The returned function unsubscribes and can be called repeatedly.
        """
        environment = self._environment
        state = self._get_session_end_state()
        if environment is None or state is None:
            raise RuntimeError("player has not joined")
        if state.result is not None:
            raise ConnectionError("world spawn subscription stream is closed")
        return environment.subscribe_world_spawn_changes(callback)

    async def wait_for_world_time_update(self, *, timeout: float = 15) -> WorldTime:
        """Wait for the next packet that changes the observed time snapshot."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return await self._environment.wait_for_time_update(timeout)

    async def wait_for_weather_update(self, *, timeout: float = 15) -> Weather:
        """Wait for the next packet that changes the observed weather snapshot."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return await self._environment.wait_for_weather_update(timeout)

    async def wait_for_world_rules_update(self, *, timeout: float = 15) -> tuple[WorldRule, ...]:
        """Wait for the next change in observed world rules."""
        if self._environment is None:
            raise RuntimeError("player has not joined")
        return await self._environment.wait_for_rules_update(timeout)

    async def wait_for_sound(
        self, name: str | None = None, *, kind: SoundKind | None = None, timeout: float = 15,
    ) -> SoundEvent:
        """Wait for the next matching server sound packet."""
        return await self._require_feedback().wait_for_sound(name, kind, timeout)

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

    def subscribe_block_events(
        self, callback: Callable[[BlockEvent], None], *,
        position: tuple[float, float, float] | None = None, kind: str | None = None,
    ) -> Callable[[], None]:
        """Call a synchronous observer for each future matching block event and return an unsubscribe function."""
        return self._require_feedback().subscribe_block_events(callback, position=position, kind=kind)

    def _require_feedback(self) -> WorldFeedbackHandler:
        if self._feedback is not None:
            return self._feedback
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
        if not catalog_enabled or self._recipes is None:
            raise RuntimeError("player has not joined")
        return self._recipes

    @property
    def recipes(self) -> tuple[Recipe, ...]:
        """Current server-issued recipes, not locally assumed vanilla recipes."""
        return self._require_recipe_catalog().snapshot()

    def get_recipe(self, recipe_id: str | int) -> Recipe | None:
        """Find a server-issued recipe by string ID or network ID."""
        return self._require_recipe_catalog().get(recipe_id)

    def plan_recipe_delta(self, recipe_id: str | int, *, times: int = 1) -> RecipeDeltaPlan | None:
        """Estimate the main inventory change for one material assignment, without sending packets.

        Materials are grouped by Recipe.ingredients. Delta counts are signed
        and include every output and any variants that cancel to zero.
        Return None if the active catalog and observed inventory do not
        establish a plan. This can be called with no window or with a locked
        recipe. Check discovery and execution separately for crafting access.
        """
        if not isinstance(times, int) or isinstance(times, bool) or times <= 0:
            raise ValueError("times must be a positive integer")
        state = self._get_session_end_state()
        if self._session is None or state is None or state.result is not None:
            return None
        return self._require_recipe_catalog().plan_delta(recipe_id, times)

    @property
    def limited_crafting(self) -> bool | None:
        """Server's doLimitedCrafting rule, or None before it is observed."""
        return None if self._environment is None else self._environment.limited_crafting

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
        On protocol 2225, craft one multi-result recipe with an empty personal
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

        await packets.send(b.SetPlayerInventoryOptionsPacket(inventory_options=b.InventoryOptions(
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
        graphics = None if graphics_mode is None else _client_option(b.GraphicsMode, graphics_mode)
        await packets.send(b.UpdateClientOptionsPacket(graphics_mode=graphics, filter_profanity=filter_profanity))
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
        if self._recipes is None:
            raise RuntimeError("player has not joined")
        return await self._recipes.stage_grid(
            source_slot, grid_slot, amount, timeout=timeout, expected_window=expected_window,
        )

    async def return_crafting_ingredient(self, grid_slot: int, destination_slot: int, amount: int = 1, *,
                                         timeout: float = 15, expected_window: ContainerWindow | None = None):
        """Return an observed grid ingredient to main inventory and return the BDS verdict.

        Supply the exact workbench window to reject a replacement before sending.
        """
        self._require_inventory_enabled()
        if self._recipes is None:
            raise RuntimeError("player has not joined")
        if not 0 <= destination_slot < 36:
            raise ValueError("destination slot must be in the main inventory (0..35)")
        return await self._recipes.return_grid(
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

    @property
    def player_id(self) -> int:
        if self._session is None or self._session.player_id is None:
            raise RuntimeError("player has not joined")
        return self._session.player_id

    @property
    def spawn_chunk_radius(self) -> int | None:
        """The server's confirmed view radius at spawn, if reported during login."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return self._session.chunk_radius

    @property
    def requested_chunk_radius(self) -> int | None:
        """Latest radius sent in a request for this session, in chunks."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return self._session.requested_chunk_radius

    @property
    def accepted_chunk_radius(self) -> int | None:
        """Latest server-reported radius for this session, in chunks."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return self._session.accepted_chunk_radius

    async def request_chunk_radius(self, radius: int) -> None:
        """Send a radius request. The server reports its own radius separately."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        await self._session.request_chunk_radius(radius)

    async def wait_for_chunk_radius_update(self, *, timeout: float = 15) -> int:
        """Wait for the next radius reported by BDS, independent of requests."""
        if self._session is None:
            raise RuntimeError("player has not joined")
        return await self._session.wait_for_chunk_radius_update(timeout)

    @property
    def published_chunk_bounds(self) -> tuple[int, int, int, int] | None:
        """Latest publisher bounds as inclusive chunk coordinates (min_x, max_x, min_z, max_z)."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.published_bounds

    @property
    def position(self) -> tuple[float, float, float] | None:
        if self._movement is None:
            raise RuntimeError("player has not joined")
        if self._owned_dry_session is not None and not self._owned_dry_session.allows_ordinary_input():
            return None
        return self._movement.position

    @property
    def navigation_start(self) -> NavigationStart | None:
        """Original centered model cell for an unused, valid owned navigation.

        Does not expose a current physical pose or grant ordinary movement.
        """
        session = self._owned_dry_session
        return None if session is None else session.navigation_start()

    @property
    def navigation_observation(self) -> NavigationObservation | None:
        """Read the current unconsumed final-input report without resuming input."""
        session = self._owned_dry_session
        return None if session is None else session.navigation_observation()

    @property
    def position_observation(self) -> PositionObservation | None:
        """Read the last accepted own position report without sending input."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        if self._owned_dry_session is not None and not self._owned_dry_session.allows_ordinary_input():
            return None
        return self._movement.position_observation

    @property
    def movement_state(self) -> MovementState:
        """Current predicted motion and inputs, and server grounding, corrections and poses."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        if self._owned_dry_session is not None and not self._owned_dry_session.allows_ordinary_input():
            raise PermissionError("owned navigation requires a current observed pose")
        return self._movement.state

    def stationary_supported_feet(self) -> tuple[float, float, float] | None:
        """Return current ordinary stopped input feet with proved dry full support.

        This read-only, live geometry witness is not a server ground report or
        a placement/mining receipt. Unknown terrain, incompatible motion or
        pose, or an unconfirmed release yields None; recheck before an action.
        """
        movement, blocks = self._movement, self._blocks
        if movement is None or blocks is None:
            raise RuntimeError("player has not joined")
        witness = movement._supported_stationary_input(blocks, survival=blocks._player_game_type == "SURVIVAL")
        return None if witness is None else witness[2]

    @property
    def movement_prediction_enabled(self) -> bool:
        """Read this session's setting, or the setting for the next join."""
        movement = self._movement
        return self._initial_movement_prediction_enabled if movement is None else movement.prediction_enabled

    async def set_movement_prediction_enabled(self, enabled: bool) -> None:
        """Change prediction for the joined, synchronized and standing player."""
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        movement, player_state = self._movement, self._player_state
        if movement is None or player_state is None:
            raise RuntimeError("player has not joined")
        await movement.set_prediction_enabled(enabled, player_state)

    def capture_simulation_state(self) -> PlayerSimulationState | None:
        """Copy a synchronized standing survival pose and nearby known terrain.

        The snapshot supports offline prediction from rest on observed dry
        surfaces with calibrated ordinary movement. Return None whenever the
        current pose or its immediate support is unconfirmed.
        Pausing online prediction leaves the server evidence requirement in
        place. Previously captured snapshots remain usable. This query sends
        no packets.
        """
        movement, blocks, player = self._movement, self._blocks, self._player_state
        ended = self._session_end_state
        if (self.protocol.number != 2225 or self.game_mode != GameType.SURVIVAL
                or movement is None or blocks is None or player is None
                or (ended is not None and ended.result is not None)
                or player.packets._reader_end_result()[0] or not player._gap_jump_allowed()):
            return None
        width, height = player._collision_size
        if (width is None or height is None or not isclose(width, 0.6, abs_tol=.001)
                or not isclose(height, 1.8, abs_tol=.001)):
            return None
        walk_speed = player.abilities.walk_speed
        if walk_speed is None or not isclose(walk_speed, 0.1, rel_tol=0, abs_tol=1e-6):
            return None
        return movement._capture_simulation_state(blocks, (width, height))

    def _usable_elytra(self) -> bool:
        if self._inventory is None or self._session is None:
            return False
        chest = self._inventory.armor_slots.get(1)
        if (chest is None or int(chest.stack_size) != 1
                or self._session.item_names.get(int(chest.id)) != "minecraft:elytra"):
            return False
        try:
            damage = read_item_user_data(bytes(chest.user_data_buffer)).get("Damage", int(chest.aux_value))
        except ValueError:
            return False
        # Vanilla elytra has 432 durability and stops working with one point left.
        return isinstance(damage, int) and 0 <= damage < 431

    async def set_gliding(self, gliding: bool) -> int | None:
        """Submit ordinary elytra input and return its tick when a request was sent.

        A start requires usable elytra in the observed chest slot and an observed
        fall. Read movement_state.gliding for the server's subsequent pose.
        """
        if gliding is True:
            self._require_inventory_enabled()
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_gliding(gliding, self._usable_elytra)

    async def set_crawling(self, crawling: bool) -> int | None:
        """Request crawl under a known low roof or stand where there is clearance.

        Return the submitted tick when a request was sent. Read
        movement_state.crawling for the server's subsequent pose.
        """
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_crawling(crawling, self._blocks)

    @property
    def manual_move_vector(self) -> tuple[float, float] | None:
        """Stored local (strafe, forward) input, not the direction sent for a target.

        None means no manual input is held; (0.0, 0.0) is a neutral input.
        Reading it does not send or wait for an input frame.
        """
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return self._movement.manual_move_vector

    def get_control_state(self, control: _Control) -> bool:
        """Read whether a manual key is held without sending input."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return self._movement.get_control_state(control)

    async def set_control_state(self, control: _Control, pressed: bool) -> None:
        """Hold or release forward, back, left, right, sprint, sneak, or jump."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.set_control_state(control, pressed)

    async def clear_control_states(self) -> None:
        """Release all manual keys and neutralize the held movement vector."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.clear_control_states()

    async def set_move_vector(self, strafe: float, forward: float) -> None:
        """Hold directional input until replaced or released. Positive means left or forward."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.set_move_vector(strafe, forward)

    async def move_to(self, position: tuple[float, float, float]) -> None:
        """Set a same-level feet target and steer to rest on the scheduled inputs."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.move_to(position)

    async def wait_for_position_sync(self, timeout: float = 15) -> tuple[float, float, float]:
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.wait_for_position_sync(timeout)

    @property
    def rotation(self) -> tuple[float, float]:
        """Local input facing as (pitch, yaw) in degrees."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return self._movement.rotation

    async def set_rotation(self, pitch: float, yaw: float) -> None:
        """Set the facing for subsequent input frames, with positive pitch looking down."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        self._movement.set_rotation(pitch, yaw)

    async def set_rotation_and_wait(
        self, pitch: float, yaw: float, *, max_step: tuple[float, float] | None = None,
        timeout: float | None = 15,
    ) -> int | None:
        """Set Bedrock facing and wait for the input frame carrying the target.

        ``max_step`` optionally limits pitch and yaw in positive finite degrees
        per submitted frame. A limit that cannot advance at protocol angle
        precision raises ValueError. Return the client tick or None if superseded.
        """
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_rotation_and_wait(pitch, yaw, max_step=max_step, timeout=timeout)

    def _look_origin(
        self, movement: Movement, source: Literal["input", "head"],
    ) -> tuple[float, float, float] | None:
        if source == "input":
            return None
        pose = self._own_view_pose(movement, source)
        if pose is None:
            raise RuntimeError("observed head position is unavailable")
        return pose[0]

    async def look_at(
        self, target: tuple[float, float, float], *, source: Literal["input", "head"] = "input",
    ) -> tuple[float, float]:
        """Aim at a world point on subsequent input frames and return (pitch, yaw).

        The default uses the movement input position. Use source="head" for the
        observed head of a grounded standing or sneaking player. If that pose is
        unavailable, raise RuntimeError before changing the aim.
        """
        movement = self._movement
        if movement is None:
            raise RuntimeError("player has not joined")
        return await movement.look_at(target, origin=self._look_origin(movement, source))

    async def look_at_and_wait(
        self, target: tuple[float, float, float], *, source: Literal["input", "head"] = "input",
        max_step: tuple[float, float] | None = None, timeout: float | None = 15,
    ) -> int | None:
        """Aim using the same sources as look_at and wait for the input submission.

        Resolve the target angles once. With ``max_step``, use the same per-frame
        pitch and yaw limits as set_rotation_and_wait. Return the submitted client
        tick, or None if replaced before submission. A timeout raises TimeoutError.
        """
        movement = self._movement
        if movement is None:
            raise RuntimeError("player has not joined")
        return await movement.look_at_and_wait(target, origin=self._look_origin(movement, source),
                                              max_step=max_step, timeout=timeout)

    async def walk_forward(self, ticks: int = 24) -> int:
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_forward(ticks)

    async def walk_backward(self, ticks: int = 24) -> int:
        """Walk opposite the facing direction; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_backward(ticks)

    async def strafe_left(self, ticks: int = 24) -> int:
        """Move left without turning; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.strafe_left(ticks)

    async def strafe_right(self, ticks: int = 24) -> int:
        """Move right without turning; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.strafe_right(ticks)

    async def walk_forward_left(self, ticks: int = 24) -> int:
        """Move diagonally forward-left; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_forward_left(ticks)

    async def walk_forward_right(self, ticks: int = 24) -> int:
        """Move diagonally forward-right; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_forward_right(ticks)

    async def walk_backward_left(self, ticks: int = 24) -> int:
        """Move diagonally backward-left; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_backward_left(ticks)

    async def walk_backward_right(self, ticks: int = 24) -> int:
        """Move diagonally backward-right; return submitted frames, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.walk_backward_right(ticks)

    async def set_sneaking(self, sneaking: bool) -> int:
        """Submit the held sneak state and return the client tick, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_sneaking(sneaking)

    async def set_sprinting(self, sprinting: bool) -> int:
        """Hold the sprint key for later forward input; return a submitted tick."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_sprinting(sprinting)

    async def set_flying(self, flying: bool) -> None:
        """Submit a flight switch if authorized and the target has changed."""
        if self._movement is None or self._player_state is None:
            raise RuntimeError("player has not joined")
        await self._movement.set_flying(flying, self._player_state)

    async def fly_to(
        self, feet_position: tuple[float, float, float], *,
        horizontal_tolerance: float = 0.35, vertical_tolerance: float = 0.35, ticks: int = 160,
    ) -> FlightResult:
        """Fly a short, clear path in Creative and release input to hover near the target."""
        if self._movement is None or self._player_state is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.fly_to(
            self._blocks, self._player_state, feet_position,
            horizontal_tolerance=horizontal_tolerance, vertical_tolerance=vertical_tolerance, ticks=ticks,
        )

    @property
    def is_swimming(self) -> bool | None:
        """Latest local-player swim metadata, or None until the server reports it."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return self._movement.swimming

    async def set_swimming(self, swimming: bool) -> int | None:
        """Submit a swim transition and return its input tick.

        Starting requires water observed in the player's center column.
        Return None when no frame was needed or water was unconfirmed.
        Server acceptance is observed separately through `is_swimming`.
        """
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.set_swimming(
            swimming, water_contact=self._blocks._water_contact, mounted=lambda: self.vehicle is not None,
        )

    async def jump(self) -> int:
        """Submit a jump press; return its tick, not confirmed server movement."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump()

    async def jump_forward(self, ticks: int = 24) -> int:
        """Jump once during forward walking; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_forward(ticks)

    async def sprint_jump_forward(self, runup_ticks: int = 8, ticks: int = 24) -> int:
        """Sprint for a run-up, jump, and keep carrying forward in one input window."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.sprint_jump_forward(runup_ticks, ticks)

    async def hop_forward(self, ticks: int = 32) -> int:
        """Repeat forward hops on level ground; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_forward(ticks)

    async def hop_backward(self, ticks: int = 32) -> int:
        """Repeat backward hops on level ground; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_backward(ticks)

    async def hop_left(self, ticks: int = 32) -> int:
        """Repeat left-strafing jumps on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_left(ticks)

    async def hop_right(self, ticks: int = 32) -> int:
        """Repeat right-strafing jumps on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_right(ticks)

    async def hop_forward_left(self, ticks: int = 32) -> int:
        """Repeat forward-left hops on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_forward_left(ticks)

    async def hop_forward_right(self, ticks: int = 32) -> int:
        """Repeat forward-right hops on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_forward_right(ticks)

    async def hop_backward_left(self, ticks: int = 32) -> int:
        """Repeat backward-left hops on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_backward_left(ticks)

    async def hop_backward_right(self, ticks: int = 32) -> int:
        """Repeat backward-right hops on level ground; return submitted frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.hop_backward_right(ticks)

    async def jump_backward(self, ticks: int = 24) -> int:
        """Jump once during backward walking; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_backward(ticks)

    async def jump_forward_left(self, ticks: int = 24) -> int:
        """Jump diagonally forward-left; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_forward_left(ticks)

    async def jump_forward_right(self, ticks: int = 24) -> int:
        """Jump diagonally forward-right; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_forward_right(ticks)

    async def jump_backward_left(self, ticks: int = 24) -> int:
        """Jump diagonally backward-left; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_backward_left(ticks)

    async def jump_backward_right(self, ticks: int = 24) -> int:
        """Jump diagonally backward-right; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_backward_right(ticks)

    async def jump_left(self, ticks: int = 24) -> int:
        """Jump once while strafing left; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_left(ticks)

    async def jump_right(self, ticks: int = 24) -> int:
        """Jump once while strafing right; return submitted moving frames."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.jump_right(ticks)

    async def stop_moving(self) -> None:
        """Stop active input; experimental navigation does not prove physical rest.

        For an active experimental action, wait for submission to cease.
        Reentrant calls from that action or its reader request the stop
        without waiting for their own completion.
        """
        if self._movement is None:
            raise RuntimeError("player has not joined")
        if self._owned_dry_session is not None:
            callback = _current_supplied_callback(self)
            supplied = self._attempt.supplied if self._attempt is not None else None
            if callback is not None and (callback.transport() is not supplied or callback.finished.is_set()):
                return
            if await self._owned_dry_session.stop(wait=callback is None):
                return
        await self._movement.stop_moving()

    async def follow_entity(self, runtime_id: int, *, ticks: int = 80,
                            stop_distance: float = 1.5) -> int:
        """Follow the latest server-observed actor position for a bounded time."""
        if self._movement is None or self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._movement.follow_entity(
            self._entities, runtime_id, ticks=ticks, stop_distance=stop_distance
        )

    def switch_follow_target(self, runtime_id: int) -> None:
        """Redirect an active follow to another actor on the next input frame."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        self._movement.switch_follow_target(runtime_id)

    def plan_navigation(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules()) -> NavigationPlan:
        """Plan one search window from the current feet block without sending packets.

        A partial plan ends at an observed waypoint for a later search.
        Conditional terrain edits use the allowed counts and observed survival inventory.
        """
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._movement.plan_navigation(self._blocks, goal, rules, edit_resources=self._navigation_edit_resources)

    async def plan_navigation_async(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules(),
                                    timeout: float | None = None) -> NavigationPlan:
        """Plan one observed search window while allowing the connection to process packets.

        No input or terrain requests are sent. A changed pose, goal, terrain or
        planning resource invalidates the read-only search (status unknown).
        A finite timeout returns budget when exhausted. Cancellation propagates.
        """
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.plan_navigation_async(
            self._blocks, goal, rules, edit_resources=self._navigation_edit_resources, timeout=timeout)

    async def navigate(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules(),
                       ticks: int = 160, timeout: float = 15, follow: bool = False,
                       on_plan: Callable[[NavigationPlan], None] | None = None,
                       on_event: Callable[[NavigationEvent], None] | None = None) -> NavigationResult:
        """Plan from the actual start, then move while rechecking terrain and the goal.

        After settling at a partial plan's waypoint, advance the horizontal
        search window. When a route needs missing announced terrain, request
        it and replan once observed. The starting vertical bounds, expansion
        limit, frame budget and timeout apply throughout the action. Reached
        means the latest stance satisfies the goal. A later interaction has
        its own server response.

        With terrain edits enabled, navigation can move a confirmed carried
        stack into the hotbar and select it. It replans after an observed break
        or a placement confirmed by both the world and the inventory. An
        uncertain edit ends with unknown. Explicit refusals return rejected
        with a reason.

        Use rules.open_passages to authorize ordinary wooden door lower halves
        or fence gates in the starting dimension. Navigation opens them with
        an observed empty hand and tries to restore their original state.

        With a top-level EntityNearGoal, follow=True keeps the action active after arrival.
        It holds the movement lock and sends no inputs while the route remains
        settled in range. It can replan for the same observed actor with the
        remaining budget. An observed death of that actor ends the follow with
        unknown. At the deadline, reached requires a confirmed arrival
        and a current stance that still matches the goal.

        If supplied, on_plan runs synchronously each time this call adopts a
        route, before sending movement for it. Callback exceptions propagate
        to this caller after movement cleanup.

        If supplied, on_event synchronously observes this call's searches,
        route changes and outcome. Observer exceptions go to the event loop's
        exception handler. Time spent observing before completion counts
        toward timeout.
        """
        if self._owned_dry_session is not None:
            if rules != NavigationRules() or follow or on_plan is not None or on_event is not None:
                return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
            return await self._owned_dry_session.navigate(goal, ticks=ticks, timeout=timeout)
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.navigate(
            self._blocks, goal, rules, ticks=ticks, timeout=timeout, follow=follow, on_plan=on_plan, on_event=on_event,
            edit_resources=self._navigation_edit_resources, apply_edit=self._apply_navigation_edit,
            click_passage=self._click_navigation_passage, passage_permission=self._navigation_passage_permission,
        )

    async def navigate_dry_waypoints(
        self, goals: tuple[NearXZGoal, ...], *, ticks: int = 160, timeout: float = 15,
    ) -> NavigationResult:
        """Submit an ordered set of local dry goals in one experimental action.

        All legs must fit one observed, same-height window and share the frame
        budget. Model endpoints are not confirmed arrivals or fresh positions.
        The ordinary navigation backend is not used as a fallback.
        """
        if self._owned_dry_session is None:
            return NavigationResult("unknown", 0, reason="owned_navigation_required")
        return await self._owned_dry_session.navigate(goals, ticks=ticks, timeout=timeout, ordered=True)

    def _navigation_passage_permission(self) -> bool | None:
        if self._player_state is not None:
            mask = 1 << int(self.protocol.binding.AbilitiesIndex.DOORS_AND_SWITCHES)
            abilities = self._player_state.abilities
            if abilities.abilities_set & mask:
                return bool(abilities.ability_values & mask)
        return None

    async def _click_navigation_passage(self, hit, authorize, watch):
        inventory, containers, blocks = self._inventory, self._containers, self._blocks
        if inventory is None or containers is None:
            return "unknown"
        selection = inventory.selected_slot, inventory.selection_revision

        def check():
            if self._navigation_passage_permission() is False:
                return "rejected"
            if (self._inventory is not inventory or self._containers is not containers or self._blocks is not blocks
                    or blocks.mining_target is not None
                    or not _observed_empty_passage_hand(inventory, self._navigation_inventory_slot,
                                                       selection=selection)):
                return "unknown"
            return "sent"

        def before_send():
            status = check()
            if status != "sent" or not authorize():
                raise _PassageClickUnavailable("unknown" if status == "sent" else status)

        if (status := check()) != "sent":
            return status
        assert hit.position is not None and hit.face is not None and hit.click_pos is not None
        await self._movement.look_at(tuple(cell + offset for cell, offset in zip(hit.position, hit.click_pos, strict=True)))
        try:
            await containers.click_block(hit.position, blocks, face=hit.face, click_pos=hit.click_pos,
                                         _before_send=before_send, _passage_owner=watch)
        except _PassageClickUnavailable as error:
            return "rejected" if error.args == ("rejected",) else "unknown"
        return "sent"

    def _navigation_edits_supported(self):
        return (self._ordinary_survival_actions_supported() and self.game_mode == GameType.SURVIVAL
                and self._inventory is not None)

    def _ordinary_survival_actions_supported(self):
        number = self.protocol.number
        return (_supports_feature(number, "ordinary_survival_actions")
                and (number != 2259 or self._blocks is not None
                     and self._blocks._verified_vanilla_palette_protocol == number
                     and self._blocks.hashed_runtime_ids and not self._blocks._custom_blocks))

    def _navigation_edit_permission_denied(self, kind):
        player = self._player_state
        if player is None:
            return False
        ability = self.protocol.binding.AbilitiesIndex
        mask = 1 << int(ability.MINE if kind == "dig" else ability.BUILD)
        abilities = player.abilities
        return bool(abilities.abilities_set & mask) and not bool(abilities.ability_values & mask)

    @staticmethod
    def _navigation_inventory_slot(inventory, slot, owned_request=None):
        item = inventory._known_main_transfer_slot(slot)
        if (item is None or inventory._request_stream_ended
                or not inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(item))
                or any(request is not owned_request for request in inventory._requests_for_endpoints(((None, slot),)))):
            return None
        return item

    def _navigation_carried_slots(self, owned_request=None):
        inventory = self._inventory
        if inventory is None or inventory._request_stream_ended:
            return {}
        slots = {slot: item for slot in range(_MAIN_INVENTORY_SIZE)
                 if (item := self._navigation_inventory_slot(inventory, slot, owned_request)) is not None}
        if (self._containers is not None and not self._containers._window_close_requested
                and any(slot < 9 for slot in slots)):
            return slots
        return {slot: item for slot, item in slots.items() if slot < 9}

    def _navigation_dig_rule(self, position, *, require_dry=True):
        blocks = self._blocks
        target = None if blocks is None else blocks._navigation_dig_target(position)
        if target is None or target[1][0].position != position:
            return None
        if require_dry and not all(
            blocks._stance_air(blocks.observed_block(part.position, layer=1)) is True
            and blocks._navigation_dig_clearance(part.position) is True for part in target[1]
        ):
            return None
        return target

    def _navigation_edit_resources(self, rules: NavigationRules, owned_request):
        if not self._navigation_edits_supported():
            return _NavigationEditResources()
        slots = self._navigation_carried_slots(owned_request)
        registry = self.item_registry
        mine_denied = self._navigation_edit_permission_denied("dig")
        build_denied = self._navigation_edit_permission_denied("place")
        # A confirmed transfer can change a stack's slot or network ID without changing its contents.
        stacks = Counter(replace(_stack_snapshot(item), net_id=None) for item in slots.values())
        resource_snapshot = (mine_denied, build_denied, registry, stacks)

        protected = rules._resolve_dimensions(self._blocks.dimension_id).protected_digs if rules.protected_digs else ()

        def can_dig(position):
            target = self._navigation_dig_rule(position, require_dry=False)
            if target is None:
                return False
            state, parts = target
            if any(part.position in protected for part in parts):
                return False
            required = state.mining_rule.required
            return bool(slots) if required is None else any(
                registry is not None and registry.name_for_id(item.id) in required for item in slots.values()
            )

        digs = can_dig if rules.max_digs != 0 and rules.dig_blocks != () and slots else None
        materials = ()
        if rules.max_placements != 0 and registry is not None and self._containers is not None:
            counts = Counter()
            for item in slots.values():
                name = registry.name_for_id(item.id) if item.id and item.stack_size > 0 else None
                if name is not None:
                    counts[name] += item.stack_size
            names = rules.support_blocks
            if names is None:
                names = (*_DEFAULT_SUPPORT_BLOCKS, *sorted(counts.keys() - set(_DEFAULT_SUPPORT_BLOCKS)))
            materials = tuple((name, counts[name]) for name in names if counts[name])
        return _NavigationEditResources(can_dig=digs, snapshot=resource_snapshot, mine_denied=mine_denied,
                                        build_denied=build_denied, placement_materials=materials)

    async def _transfer_navigation_item(self, inventory, source, destination, slots, admit, time_left):
        containers = self._containers
        if containers is None:
            return "unreachable"
        source_before, destination_before = (_stack_snapshot(slots[index]) for index in (source, destination))
        endpoints = frozenset(((None, source), (None, destination)))
        owned_window = None
        confirmed_item = None
        moving_to_empty = destination_before.item_id == 0

        def remember_window(window):
            nonlocal owned_window
            owned_window = window

        def require_transfer_slots():
            if (not admit(None)
                    or _stack_snapshot(self._navigation_inventory_slot(inventory, source)) != source_before
                    or _stack_snapshot(self._navigation_inventory_slot(inventory, destination)) != destination_before):
                raise _InventoryMoveNotSubmitted("navigation inventory changed before transfer")

        def confirm_swap():
            nonlocal confirmed_item
            confirmed_item = source_before

        def confirm_move(amount):
            nonlocal confirmed_item
            item = inventory._observed_stack(destination)
            if (amount == source_before.count and item is not None
                    and item == replace(source_before, net_id=item.net_id)):
                confirmed_item = item

        failure = rejection = None
        try:
            window = containers.window
            if window is None:
                window = await containers.open_inventory_screen(
                    timeout=time_left(), _on_observed=remember_window, _before_send=require_transfer_slots,
                )
            require_transfer_slots()

            transfer_started = False

            def window_current():
                return containers.window is window and not containers._window_close_requested

            def check_submission():
                nonlocal transfer_started
                if not window_current():
                    return False
                # The checked transfer registers its request before calling this guard.
                pending = inventory._requests_for_endpoints(endpoints)
                if len(pending) != 1 or pending[0].endpoints != endpoints or pending[0].submitted:
                    return False
                own, = pending
                transfer_started = (
                    _stack_snapshot(self._navigation_inventory_slot(inventory, source, own)) == source_before
                    and _stack_snapshot(self._navigation_inventory_slot(inventory, destination, own)) == destination_before
                    and admit(own, submitting=True)
                )
                return transfer_started

            if moving_to_empty:
                def move_window_current():
                    if not transfer_started:
                        return check_submission()
                    # Both endpoints are player slots, so the matching verdict
                    # can still settle them after navigation closes its window.
                    return self._inventory is inventory and not inventory._request_stream_ended

                reply = await inventory.move_item(
                    source, destination, source_before.count, timeout=time_left(),
                    _expected_slots=(source_before, destination_before), _window_is_current=move_window_current,
                    _on_range_confirmed=confirm_move,
                )
            else:
                reply = await inventory.swap_items(
                    source, destination, timeout=time_left(), _checked_window=check_submission, _on_confirmed=confirm_swap,
                )
            if reply is None:
                return "unknown"
            if reply.result.name != "SUCCESS":
                operation = "move" if moving_to_empty else "swap"
                rejection = ("rejected", f"inventory_{operation}:{reply.result.name}")
                return rejection
            if (confirmed_item is None
                    or _stack_snapshot(self._navigation_inventory_slot(inventory, source)) != destination_before
                    or _stack_snapshot(self._navigation_inventory_slot(inventory, destination)) != confirmed_item):
                return "unknown"
        except BaseException as error:
            failure = error
            raise
        finally:
            if owned_window is not None and owned_window is containers.window:
                try:
                    # An owned window still needs a close request when the transfer wait was interrupted.
                    remaining = time_left()
                    cleanup_time = min(remaining, 1) if remaining > 0 else 1
                    async with asyncio.timeout(cleanup_time):
                        await containers.close_window(timeout=cleanup_time, _expected_window=owned_window)
                except Exception as error:
                    if failure is None and rejection is None:
                        raise
                    if failure is not None:
                        failure.add_note(f"navigation inventory close failed: {error!r}")
        return confirmed_item

    async def _apply_navigation_edit(self, edit: NavigationEdit, valid_stance, validate_edit, mark_submitted,
                                     refresh_edit, advance, deadline, record_mining_release):
        blocks, movement, inventory, creative = self._blocks, self._movement, self._inventory, self._creative
        if (blocks is None or movement is None or inventory is None or creative is None
                or not valid_stance() or not self._navigation_edits_supported()):
            return "unreachable"
        if self._navigation_edit_permission_denied(edit.kind):
            validate_edit(None)
            return "unreachable"
        registry = self.item_registry
        generation = creative._game_mode_generation
        slots = self._navigation_carried_slots()
        loop = asyncio.get_running_loop()

        def time_left():
            return max(0, deadline - loop.time())

        dig = edit.kind == "dig"
        tower = edit._tower_landing
        dig_target = self._navigation_dig_rule(edit.position) if dig else None
        if dig and (dig_target is None or dig_target[0].name != edit.block_name):
            validate_edit(None)
            return "unknown"
        if not dig and blocks._navigation_support_state(edit.block_name) is None:
            validate_edit(None)
            return "unknown"
        placement_goal = None if dig else BlockPlacementGoal(edit.position)
        dig_parts = () if dig_target is None else dig_target[1]
        paired_break = dig_parts if len(dig_parts) > 1 else ()
        dig_outline = blocks._navigation_door_outline_at if paired_break else None

        def click_ray():
            if dig:
                return blocks._sample_mining_face(edit.position, encoded=True, outline_at=dig_outline)
            probe = (_tower_top_probe(blocks, edit.stance) if tower is not None
                     else _block_placement_probe(placement_goal, blocks))
            return BlockRaycastResult("miss", blocks.dimension_id) if probe is None else probe(movement.input_position)

        def eligible(item):
            name = None if registry is None else registry.name_for_id(item.id)
            if not dig:
                return name == edit.block_name and item.stack_size > 0
            required = dig_target[0].mining_rule.required
            return required is None or name in required

        selected = inventory.selected_slot
        slot = next((index for index in sorted(slots, key=lambda index: (index != selected, index))
                     if eligible(slots[index])), None)
        if slot is None:
            return "unreachable"
        item = slots[slot]
        before = _stack_snapshot(item)
        selection = inventory.selection_revision
        submitted = False

        def current_edit(owned_request=None):
            if (not valid_stance() or self._blocks is not blocks or self._inventory is not inventory
                    or self._creative is not creative or creative._game_mode_generation is not generation
                    or not self._navigation_edits_supported() or self.item_registry is not registry):
                return False
            if self._navigation_edit_permission_denied(edit.kind):
                if not submitted:
                    validate_edit(owned_request)
                return False
            return True

        def mining_idle():
            return not blocks._mining_lock.locked() and blocks.mining_target is None

        def admit(owned_request, *, submitting=False):
            if not current_edit(owned_request) or not mining_idle() or inventory.selection_revision != selection:
                return False
            # Validate the click geometry before changing the hand or either slot.
            if submitting:
                return click_ray().status == "hit" and mark_submitted(owned_request)
            return validate_edit(owned_request) and click_ray().status == "hit"

        def preconditions():
            return (current_edit()
                    and _stack_snapshot(self._navigation_inventory_slot(inventory, slot)) == before)

        def held():
            return (preconditions() and inventory.selection_revision == selection
                    and inventory.selected_slot == slot)

        def mark():
            nonlocal submitted
            submitted = mark_submitted(None)
            return submitted

        def verify_selection():
            if not preconditions() or not admit(None):
                raise MiningFaceUnavailable("target_changed")

        try:
            if not admit(None):
                return "unknown"
            transferred = slot >= 9
            if transferred:
                destination = min((index for index in slots if index < 9
                                   and slots[index].net_id_variant != item.net_id_variant),
                                  key=lambda index: (bool(slots[index].id), index != selected, index), default=None)
                if destination is None:
                    return "unreachable"
                try:
                    result = await self._transfer_navigation_item(
                        inventory, slot, destination, slots, admit, time_left,
                    )
                except OSError:
                    # A transport failure can leave the inventory request awaiting its verdict.
                    return "unknown"
                if not isinstance(result, HeldItemStack):
                    return result
                slot = destination
                item = self._navigation_inventory_slot(inventory, slot)
                if _stack_snapshot(item) != result:
                    return "unknown"
                before = result
            if slot != selected or transferred:
                if not await refresh_edit():
                    return "unknown"
                await inventory.announce_equipment(slot, item, _before_send=verify_selection)
                expected_selection = selection + int(slot != selected)
                if inventory.selection_revision != expected_selection:
                    return "unknown"
                selection = expected_selection
            if not held():
                return "unknown"
            if dig:
                if not await refresh_edit():
                    return "unknown"

                def check_start():
                    if held():
                        if self._navigation_dig_rule(edit.position) != dig_target:
                            validate_edit(None)
                        elif mark():
                            return
                    raise MiningFaceUnavailable("target_changed")

                def accept_air(update):
                    state = blocks._vanilla_state(update.runtime_id)
                    return state is not None and state.is_air

                async def send_actions(actions, *, before_send, build_item_use):
                    if build_item_use is not None:
                        return await movement._send_block_actions_owned(
                            actions, before_send=before_send, build_item_use=build_item_use,
                        )
                    # START may have reached the server before cancellation or timeout.
                    async with asyncio.timeout(1):
                        return await movement._send_block_actions_owned(actions, before_send=before_send)

                async def advance_mining():
                    current_item = self._navigation_inventory_slot(inventory, slot)
                    if (not current_edit() or not target_still_safe()
                            or inventory.selection_revision != selection or inventory.selected_slot != slot
                            or current_item is None or not eligible(current_item)):
                        raise MiningFaceUnavailable("target_changed")
                    return await advance()

                def target_still_safe():
                    if not paired_break:
                        return self._navigation_dig_rule(edit.position) == dig_target
                    # The two valid removal packets can arrive in either order.
                    for part in dig_parts:
                        current = blocks.observed_block(part.position)
                        if ((current != part and blocks._stance_air(current) is not True)
                                or blocks._stance_air(blocks.observed_block(part.position, layer=1)) is not True
                                or blocks._navigation_dig_clearance(part.position) is not True):
                            return False
                    return True

                try:
                    await blocks.mine_block(
                        edit.position, face=None, timeout=time_left(), before_start=check_start, _accept_update=accept_air,
                        _send_actions=send_actions, _advance=advance_mining, _outline_at=dig_outline,
                        _paired_break=paired_break,
                    )
                except (Exception, asyncio.CancelledError) as error:
                    if getattr(error, "mining_release_unconfirmed", False) is True:
                        receipt = getattr(error, "break_receipt", None)
                        if (not isinstance(receipt, BlockUpdate) or receipt.position != edit.position
                                or receipt.layer != 0):
                            receipt = None
                        record_mining_release(receipt)
                    raise
                air = all(blocks._stance_air(blocks.observed_block(part.position, layer=layer)) is True
                          for part in dig_parts for layer in (0, 1))
                return "confirmed" if air and (not paired_break or target_still_safe()) else "unknown"
            if self._containers is None:
                return "unreachable"
            if tower is not None:
                hit = click_ray()
                if hit.status != "hit" or not await refresh_edit():
                    return "unknown"
                await movement.look_at(tuple(cell + local for cell, local in zip(hit.position, hit.click_pos, strict=True)))
                for i in range(4):
                    await advance(takeoff=held if i == 0 else None)
                if not movement._tower_above_placement(tower):
                    return "unknown"
            eye = movement.input_position
            hit = click_ray()
            if hit.status != "hit":
                return "unknown" if hit.status == "unknown" else "unreachable"
            assert hit.position is not None and hit.face is not None and hit.click_pos is not None
            await movement.look_at(tuple(cell + local for cell, local in zip(hit.position, hit.click_pos, strict=True)))
            if tower is None and not await refresh_edit():
                return "unknown"

            def validate_click():
                if (not held() or not mining_idle() or movement.input_position != eye
                        or click_ray() != hit):
                    return False
                return mark()

            result = await observe_placement(
                self._containers, blocks, creative, hit.position, face=hit.face, click_pos=hit.click_pos,
                expected_block_name=edit.block_name, timeout=time_left(), _validate_click=validate_click, _advance=advance,
            )
            if result.reason == "observations_complete":
                state = blocks._observed_2225_block_state(edit.position)
                if (state is not None and state.name == edit.block_name
                        and blocks._stance_support(edit.position) is True
                        and blocks.observed_block_collision_boxes(edit.position) == (_UNIT_BOX,)
                        and blocks._stance_air(blocks.observed_block(edit.position, layer=1)) is True):
                    if tower is not None:
                        while movement._jump_floor_y is not None:
                            await advance()
                        await advance()
                        await advance()
                    self._notify_placement_completion(result, self._placement_completion_observers,
                                                      "placement completion observer failed")
                    return "confirmed"
            return "unknown" if submitted else "unreachable"
        except (MiningAborted, MiningFaceUnavailable, TimeoutError, ConnectionError, _InventoryMoveNotSubmitted):
            return "unknown"
        except Exception:
            if submitted:
                return "unknown"
            raise

    async def approach_block(self, position: tuple[int, int, int], *,
                             ticks: int = 160, search_radius: int = 8,
                             vertical_radius: int = 4) -> BlockApproach:
        """Reach a horizontal face of an observed block over several levels.

        The search stays within search_radius blocks along each horizontal axis
        and within vertical_radius levels vertically from the start. Each edge
        changes height by at most one block and needs observed clearance and suitable support.
        A descent needs two clear, supported lower columns. Each ascent can
        submit one ordinary jump and needs overhead clearance in both columns.
        Movement and each server landing confirmation share the frame budget.

        On predicted arrival, return the feet block and Bedrock face ready for
        a subsequent interaction. The result counts submitted moving frames.
        Other outcomes report insufficient terrain
        evidence, no route in bounds, an explicit stop or budget exhaustion.
        """
        if self._movement is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._movement.approach_block(
            self._blocks, position, ticks=ticks, search_radius=search_radius, vertical_radius=vertical_radius,
        )

    async def wait_for_block_update(
        self, position: tuple[int, int, int], *, layer: int = 0, timeout: float = 15
    ) -> BlockUpdate:
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.wait_for_update(position, layer=layer, timeout=timeout)

    def observed_block(
        self, position: tuple[int, int, int], *, layer: int = 0
    ) -> BlockObservation | None:
        """Last server-supplied block, or None until that position is known."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.observed_block(position, layer=layer)

    def observed_block_state(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockStateObservation | None:
        """Return the cached vanilla state snapshot, or None if it cannot be resolved."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.observed_block_state(position, layer=layer)

    def block_state_by_id(self, runtime_id: int) -> BlockState | None:
        """Resolve a vanilla runtime ID using the current joined session's palette."""
        blocks = self._blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.block_state_by_id(runtime_id)

    def block_light(self, position: tuple[int, int, int]) -> int | None:
        """Calculate settled block light at a supported observed cell in the current dimension."""
        blocks = self._blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.block_light(position)

    def sky_light(self, position: tuple[int, int, int]) -> int | None:
        """Calculate structural sky light from observed terrain on a clear-noon scale."""
        blocks = self._blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.sky_light(position)

    async def terrain_column(self, column: tuple[int, int]) -> TerrainColumnSnapshot | None:
        """Read current and stored block layers for a column in the active dimension.

        Requires terrain_storage on this join. Waits for already observed
        terrain to commit and sends no packets. A dimension change or ended
        session during the read invalidates the query.
        """
        _validate_column(column)
        blocks, writer = self._blocks, self._terrain_writer
        if blocks is None or writer is None:
            raise RuntimeError("terrain_column requires a joined session with terrain storage")
        dimension, epoch = blocks.dimension_id, blocks._terrain_epoch

        def require_current_world() -> None:
            if self._blocks is not blocks or blocks._closed or self.session_end is not None:
                raise ConnectionError("terrain session ended during the column query")
            if blocks.dimension_id != dimension or blocks._terrain_epoch != epoch:
                raise ColumnCoverageInvalidated("dimension_changed")

        require_current_world()
        await writer.wait_for_query()
        require_current_world()
        stored = await writer.storage._load(column, writer.protocol, dimension)
        require_current_world()
        return TerrainColumnSnapshot._create(
            column, writer.storage.world_key, writer.protocol, dimension, blocks._current_terrain_column(column), stored,
        )

    def observed_block_collision_boxes(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockCollisionBoxes | None:
        """Read the cached layer's immutable block-local collision boxes without sending packets.

        Each box is (minX, minY, minZ, maxX, maxY, maxZ) and may extend outside
        the block. Return () for known empty geometry or None when unknown.
        """
        if self._blocks is None or self.session_end is not None:
            return None
        return self._blocks.observed_block_collision_boxes(position, layer=layer)

    def observed_block_entity(self, position: tuple[int, int, int]) -> nbt.CompoundTag | None:
        """Return an independent copy of the latest observed block entity NBT.

        Return None when the position has no current block entity observation.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.observed_block_entity(position)

    def subscribe_block_entity_updates(
        self, callback: Callable[[BlockEntityUpdate], None], *,
        position: tuple[int, int, int] | None = None, dimension_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future direct server block entity updates after the cache is updated.

        The synchronous callback receives its own mutable NBT copy. Filters are
        optional. The returned function stops delivery, as does session end.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.subscribe_block_entity_updates(callback, position=position, dimension_id=dimension_id)

    @property
    def dimension_bounds(self) -> DimensionBounds | None:
        """Read the current terrain's effective block Y range without sending packets."""
        if self._blocks is None or self.session_end is not None:
            return None
        return self._blocks.dimension_bounds

    def observed_biome(self, position: tuple[int, int, int]) -> int | None:
        """Read the latest observed numeric biome ID at this block position.

        Return None when the current dimension has no observation for it.
        This cache query sends no packets.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.observed_biome(position)

    def find_blocks(
        self, names: str | int | Iterable[str] | Iterable[int] | None = None, *,
        radius: int = 16, limit: int | None = None,
        predicate: Callable[[BlockMatch], bool | None] | None = None,
        center: tuple[float, float, float] | None = None,
    ) -> BlockSearchResult:
        """Search cached primary-layer blocks in the current dimension.

        Each coordinate of center is floored to a block coordinate. Omit center
        to use the player's synchronized position.

        Pass a name, a Bedrock session runtime ID, an iterable of names, or an
        iterable of IDs. Bare names use the minecraft namespace. Hash sessions
        accept signed 32-bit representations of their IDs. Omit names to test
        every observed block with the predicate. ID and predicate-only matches
        can have name=None.

        The radius includes its boundary. Results are filtered before sorting by
        squared distance, X, Y and Z and applying limit. Completeness requires enough
        cached information to evaluate the selector throughout the sphere. A predicate
        result of None omits that match and makes complete false. This query sends no packets.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.find_blocks(names, radius=radius, limit=limit, predicate=predicate, center=center)

    def find_block(
        self, names: str | int | Iterable[str] | Iterable[int] | None = None, *, radius: int = 16,
        predicate: Callable[[BlockMatch], bool | None] | None = None,
        center: tuple[float, float, float] | None = None,
    ) -> BlockSearchResult:
        """Run find_blocks with limit=1 and the same completeness rules."""
        return self.find_blocks(names, radius=radius, limit=1, predicate=predicate, center=center)

    def find_block_vein(
        self, position: tuple[int, int, int], *, max_blocks: int = 100,
        max_distance: int = 16, flood_radius: int = 1,
    ) -> BlockSearchResult:
        """Find the observed primary-layer vein of the seed's vanilla block name.

        Traverse breadth-first from the seed, considering neighbors in
        lexicographic (X, Y, Z) order. The Chebyshev flood radius and seed-relative
        Manhattan distance are inclusive. Known air and coordinates outside the
        dimension's known height yield a complete empty result. An unresolved
        seed, unknown reachable neighbors, or omitted matches make the result
        incomplete. This cache query sends no packets.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.find_block_vein(
            position, max_blocks=max_blocks, max_distance=max_distance, flood_radius=flood_radius,
        )

    def _own_view_pose(
        self, movement: Movement, source: Literal["input", "head"],
    ) -> tuple[tuple[float, float, float] | None, tuple[float, float]] | None:
        if source == "input":
            return movement.raycast_pose
        if source != "head":
            raise ValueError("source must be 'input' or 'head'")
        state = self._player_state
        if state is None or state.abilities.flying is not False:
            return None
        return movement._entity_cursor_pose()

    def raycast_block(
        self, *, max_distance: float = 5.0, source: Literal["input", "head"] = "input",
    ) -> BlockRaycastResult:
        """Trace the current eye and input facing through cached primary block outlines.

        A hit provides the first surface, Bedrock face, local click point and distance.
        A missing pose or insufficient local shape data yields unknown.
        Use source="head" for the observed head of a grounded standing or sneaking player.
        The maximum distance must be finite and nonnegative.
        """
        blocks = self._blocks
        if blocks is None:
            raise RuntimeError("player has not joined")
        return blocks._raycast_public_view(self._own_view_pose(blocks.movement, source), max_distance)

    def raycast_mining_screen(
        self, screen_x: float, screen_y: float, *, vertical_fov: float, aspect_ratio: float,
    ) -> BlockRaycastResult:
        """Select a block at a normalized point in the application's perspective view.

        Coordinates run from the top-left (0, 0) to bottom-right (1, 1).
        Supply the application camera's vertical field of view in degrees and
        viewport width/height ratio. It must share the current input eye and
        facing. This read-only query uses the active touch pick range and first
        visible outline, without changing aim or submitting an action. A hit
        selects a block, not proof it can be mined or that it was broken.
        Actual actions still use the normal aiming and mining APIs.
        """
        blocks = self._blocks
        if blocks is None:
            raise RuntimeError("player has not joined")
        eye, rotation = blocks.movement.raycast_pose
        ray = _screen_ray_rotation(rotation, screen_x, screen_y, vertical_fov, aspect_ratio)
        return blocks._raycast_public_view((eye, ray), blocks._pick_range)


    def estimate_sourceless_explosion_damage(
        self, center: tuple[float, float, float], radius: float, *,
        target_runtime_id: int | None = None, raw: bool = False,
    ) -> float | None:
        """Estimate one vanilla Bedrock 2225 script explosion with source omitted.

        Omit the target for the local player. Raw mode uses distance and cached
        terrain exposure and also supports observed standing remote players.
        Standing adult sheep and temperate adult cows and pigs are supported for
        script radii 0.25–2 in the vanilla 1.26.66 Overworld on Normal difficulty.
        Standing iron golems with observed zero absorption are supported for
        raw script radii 0.75–2 under the same world conditions.
        These targets need a trusted standing feet position and the latest reported
        velocity must be consistent with standing.
        The default applies observed local armor under supported conditions.
        Unknown state yields None. The synchronous query sends no packets.
        """
        return _estimate_sourceless_explosion_damage(
            self, center, radius, target_runtime_id=target_runtime_id, raw=raw,
        )

    def estimate_tnt_base_damage(
        self, tnt_runtime_id: int, *, target_runtime_id: int | None = None,
    ) -> TntDamageEstimate | None:
        """Estimate unmitigated damage if the observed TNT exploded now.

        The synchronous query sends no packets. The estimate uses the last observed
        position of the primed TNT, cached terrain, and vanilla strength 4. The
        default target is the local standing player. In the vanilla 1.26.66
        Overworld on Normal difficulty, a visible grounded standing survival
        player, standing adult temperate pig, or standing iron golem can also
        be the target. They require known feet, body and support. Unknown
        required observations return None.
        """
        return _estimate_tnt_base_damage(self, tnt_runtime_id, target_runtime_id=target_runtime_id)

    def estimate_tnt_damage(self, tnt_runtime_id: int) -> float | None:
        """Estimate damage to the local player from a primed TNT's observed position.

        Positive estimates require supported survival state and known ordinary
        equipment on peaceful, easy, normal, or hard difficulty. A confirmed
        target beyond the modeled reach returns 0.0. Unknown required
        observations return None. The synchronous query sends no packets.
        """
        return _estimate_tnt_damage(self, tnt_runtime_id)

    def raycast_player_view(self, runtime_id: int, *, max_distance: float = 5.0) -> BlockRaycastResult:
        """Trace a visible remote player's observed view through cached block outlines.

        A hit gives the first surface in the current dimension. A missing pose or
        insufficient block data yields unknown. This query sends no packets.
        """
        blocks, entities = self._blocks, self._entities
        if blocks is None or entities is None:
            raise RuntimeError("player has not joined")
        return blocks._raycast_public_view(entities.player_view_pose(runtime_id), max_distance)

    def raycast_entity_view(self, runtime_id: int, *, max_distance: float = 5.0) -> BlockRaycastResult:
        """Trace the last observed view of a visible remote player or supported animal.

        On vanilla protocol 2225, adult sheep, cows, pigs, and mooshrooms
        require trusted feet, a grounded movement report, a standing pose,
        and observed default width, height, and scale. The origin follows
        the reported head yaw, and the ray follows the main yaw and pitch.

        The finite, nonnegative distance is a Euclidean length in world blocks.
        The query returns unknown when the pose or cached outlines are
        insufficient and sends no packets.
        """
        blocks, entities = self._blocks, self._entities
        if blocks is None or entities is None:
            raise RuntimeError("player has not joined")
        return blocks._raycast_public_view(entities.entity_view_pose(runtime_id), max_distance)

    def raycast_block_towards(
        self, point: tuple[float, float, float], *, max_distance: float = 5.0,
        source: Literal["input", "head"] = "input",
    ) -> BlockRaycastResult:
        """Read cached outlines along a ray from the current eye toward a world point.

        The point sets the direction from the selected source. The finite,
        nonnegative distance limits the ray. See raycast_block for the sources.
        """
        blocks = self._blocks
        if blocks is None:
            raise RuntimeError("player has not joined")
        pose = self._own_view_pose(blocks.movement, source)
        return blocks._raycast_public_towards(None if pose is None else pose[0], point, max_distance)

    def can_see_block(self, position: tuple[int, int, int], *,
                      source: Literal["input", "head"] = "input") -> bool | None:
        """Check the cached line from the current eye to the center of an observed cell.

        Return True on reaching the cell, False for an earlier blocking outline,
        or None when the required observations are unknown. The target's own
        outline is ignored. This query sends no packets.
        The default uses the input eye. Use source="head" for the observed head
        of a grounded standing or sneaking player.
        """
        position = _mining_position(position, label="block position")
        if source not in ("input", "head"):
            raise ValueError("source must be 'input' or 'head'")
        blocks = self._blocks
        if blocks is None:
            return None
        if source == "input":
            return blocks.can_see_block(position)
        pose = self._own_view_pose(blocks.movement, source)
        return None if pose is None or pose[0] is None else blocks.can_see_block(position, eye=pose[0])

    def column_coverage(self, column: tuple[int, int]) -> ColumnCoverage:
        """Read current coverage for one integer (chunk x, chunk z) without sending a packet."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.column_coverage(column)

    async def wait_for_column_coverage(
        self, column: tuple[int, int], sections: range, *, timeout: float = 15,
    ) -> ColumnCoverage:
        """Wait for all section Y indices in an ascending range, without requesting them.

        Unload and dimension change raise ColumnCoverageInvalidated, and an ended
        packet stream raises ConnectionError. Cancelling this wait is local to it.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.wait_for_column_coverage(column, sections, timeout=timeout)

    async def wait_for_terrain_coverage(
        self, columns: Mapping[tuple[int, int], range], *, timeout: float = 15,
    ) -> tuple[ColumnCoverage, ...]:
        """Wait for all selected sections to be cached together in the current dimension.

        Pass a nonempty mapping from integer (chunk x, chunk z) pairs to ascending
        section Y ranges. Return immutable snapshots in mapping order without
        sending requests. Unload and dimension change raise ColumnCoverageInvalidated,
        and an ended packet stream raises ConnectionError.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.wait_for_terrain_coverage(columns, timeout=timeout)

    def subscribe_column_coverage(self, callback: Callable[[ColumnCoverageEvent], None]) -> Callable[[], None]:
        """Observe future loaded, coverage growth and unloaded events synchronously."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.subscribe_column_coverage(callback)

    def subscribe_block_changes(
        self, callback: Callable[[BlockChange], None], *, dimension_id: int | None = None,
        position: tuple[int, int, int] | None = None, layer: int | None = None,
        on_dimension_leave: Callable[[int, int], None] | None = None,
    ) -> Callable[[], None]:
        """Observe immutable before/after values from sparse updates in packet order.

        With ``on_dimension_leave``, ``position`` is required and the subscription is bound
        to ``dimension_id`` or the current terrain dimension at registration. On leaving that
        dimension, the subscription ends and the callback receives the old and new IDs
        synchronously after the old terrain is cleared.
        """
        if on_dimension_leave is not None and position is None:
            raise ValueError("on_dimension_leave requires a position")
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.subscribe_block_changes(
            callback, dimension_id=dimension_id, position=position, layer=layer, on_dimension_leave=on_dimension_leave,
        )

    async def request_sub_chunk(self, position: tuple[int, int, int]) -> None:
        """Ask BDS for the containing section; inspect observed_block afterwards."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        await self._blocks.request_sub_chunk(position)

    def observed_bed(self, position: tuple[int, int, int]) -> BedObservation | None:
        """Read an observed bed half and the occupation reported by its head."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return self._beds.observed(position)

    @property
    def is_sleeping(self) -> bool | None:
        """Return the sleep flag most recently reported for this player."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return self._beds.sleeping

    @property
    def sleeping_bed(self) -> tuple[int, int, int] | None:
        """Return the reported bed position while the player is sleeping."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return self._beds.sleeping_bed

    @property
    def player_respawn_point(self) -> PlayerRespawnPoint | None:
        """Return the latest personal respawn point reported by the server."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return self._beds.respawn_point

    def subscribe_bed_events(self, callback: Callable[[_BedEvent], None]) -> Callable[[], None]:
        """Observe future local bed events synchronously in the current session.

        The callback receives "sleep", "wake", or "respawn_point_invalidated"
        after the corresponding server observation updates the local cache.
        The returned function removes this registration.
        """
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return self._beds.subscribe(callback)

    async def sleep(self, position: tuple[int, int, int], *, face: int = 1,
                    timeout: float = 15) -> tuple[int, int, int]:
        """Use the observed bed and await this player's confirmed bed position."""
        self._require_inventory_enabled()
        if self._beds is None:
            raise RuntimeError("player has not joined")
        return await self._beds.sleep(position, face=face, timeout=timeout)

    async def stop_sleeping(self) -> None:
        """Submit the Leave Bed input."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        await self._beds.stop_sleeping()

    async def wake(self, *, timeout: float = 15) -> None:
        """Leave the observed sleep session and await the server's awake flag."""
        if self._beds is None:
            raise RuntimeError("player has not joined")
        await self._beds.wake(timeout=timeout)

    def observed_sign(self, position: tuple[int, int, int]) -> SignObservation | None:
        """Return both sides from an observed sign update, or None if unknown."""
        if self._signs is None:
            raise RuntimeError("player has not joined")
        return self._signs.observed(position)

    @property
    def sign_editor(self) -> SignEditor | None:
        """Return the current server-opened sign editor, if one is active."""
        return None if self._signs is None else self._signs.editor

    async def wait_for_sign_open(
        self, *, position: tuple[int, int, int] | None = None, timeout: float | None = 15,
    ) -> SignEditor:
        """Observe the next matching sign open in this session without sending a packet."""
        if self._signs is None:
            raise RuntimeError("player has not joined")
        return await self._signs.wait_for_open(position=position, timeout=timeout)

    async def submit_sign_text(self, editor: SignEditor, text: str) -> None:
        """Submit text to the opened side of this editor, preserving the other side.

        The editor must still be active and both sides and wax status must be
        known. A later server observation confirms the resulting sign text.
        """
        if self._signs is None:
            raise RuntimeError("player has not joined")
        await self._signs.submit_text(editor, text)

    async def edit_sign(self, position: tuple[int, int, int], text: str, *, face: int,
                        timeout: float = 15) -> SignSide:
        """Click a known sign and submit the edit to the side opened by the server.

        The returned side describes the submitted write. Confirm the text from a
        subsequent server observation. Both sides of the sign must have been observed.
        """
        self._require_inventory_enabled()
        if self._signs is None:
            raise RuntimeError("player has not joined")
        return await self._signs.edit(position, text, face=face, timeout=timeout)

    def _require_inventory_enabled(self) -> None:
        if not self._inventory_enabled:
            raise RuntimeError("inventory is disabled for this bot")

    def inventory_count(self, item_id: int) -> int:
        """Count items in the latest applied inventory snapshot, which may be stale."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return self._inventory.count_item(item_id)

    async def wait_for_inventory_item_count(
        self, item_id: int, minimum: int, *, timeout: float = 15
    ) -> int:
        """Wait for a server-observed item count to reach the minimum.

        Raise RuntimeError if a main inventory slot update failed and fresh
        server observations have not yet restored the missing slots.
        """
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return await self._inventory.wait_for_item_count(
            item_id, minimum, timeout=timeout
        )

    async def select_hotbar(self, slot: int) -> None:
        """Request a hotbar slot; observe BDS to confirm the equipped item."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        await self._inventory.select_hotbar(slot)

    @property
    def last_cursor_observation(self) -> CursorObservation | None:
        """Read the last server report for the active connection's inventory UI cursor.

        Return None until a report arrives and after the connection ends. The
        cursor may have changed since the report. A stack response can report
        count and stack network ID, while item details require a full descriptor.
        """
        inventory = self._inventory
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
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return self._inventory.held_item

    async def wait_for_held_item_change(self, *, timeout: float | None = 15) -> HeldItemSnapshot:
        """Wait for the first changed main-hand snapshot after this call starts.

        A change can follow a successful local submission or a server report
        for this player.
        """
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return await self._inventory.wait_for_held_item_change(timeout=timeout)


    def get_book(self, slot: int) -> BookSnapshot | None:
        """Read the observed book in a main inventory slot."""
        self._require_inventory_enabled()
        if self._books is None:
            raise RuntimeError("player has not joined")
        return self._books.get(slot)

    async def wait_for_book_update(self, slot: int, *, timeout: float = 15) -> BookSnapshot | None:
        """Wait for an observed book change in this slot, including removal."""
        self._require_inventory_enabled()
        if self._books is None:
            raise RuntimeError("player has not joined")
        return await self._books.wait_for_update(slot, timeout=timeout)

    async def edit_book(
        self, slot: int, operation: BookEdit, page_index: int = 0, text: str = "", other_index: int = 0,
    ) -> None:
        """Submit a page operation on an observed writable book."""
        self._require_inventory_enabled()
        if self._books is None:
            raise RuntimeError("player has not joined")
        await self._books.edit(slot, operation, page_index, text, other_index)

    async def sign_book(self, slot: int, title: str, author: str | None = None) -> None:
        """Submit a signing request with the given author or this player's name."""
        self._require_inventory_enabled()
        if self._books is None:
            raise RuntimeError("player has not joined")
        await self._books.sign(slot, title, author)

    @property
    def inventory_slots(self) -> dict[int, object]:
        """Latest server-described player inventory slots."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("bot is not joined")
        return self._inventory.slots

    def subscribe_inventory_changes(
        self, callback: Callable[[InventorySlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe future server-reported changes in the player's main inventory.

        Each synchronous callback sees the state after a complete update or matched
        verdict. Omit slot to watch every main inventory slot. The returned function
        unsubscribes and can be called repeatedly.
        """
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return self._inventory.subscribe_inventory_changes(callback, slot=slot)

    @property
    def game_mode(self) -> GameType | None:
        """Server-reported game mode for this player, or None before it is known."""
        return None if self._creative is None else self._creative.game_mode

    def subscribe_game_mode(self, callback: Callable[[GameType | None], None]) -> Callable[[], None]:
        """Observe future changes in this player's effective game mode in the joined session.

        The synchronous callback receives the updated game_mode, including None
        when the server reports an unresolved mode. The returned function
        removes this registration and can be called repeatedly.
        """
        creative = self._require_creative_inventory()
        state = self._get_session_end_state()
        if state is None:
            raise RuntimeError("player has not joined")
        if state.result is not None:
            raise ConnectionError("game mode subscription stream is closed")
        return creative.subscribe_game_mode(callback)

    @property
    def creative_catalog(self) -> CreativeCatalog | None:
        """Latest server-issued creative groups and entries, or None before receipt."""
        return None if self._creative is None else self._creative.catalog

    def _require_creative_inventory(self) -> CreativeInventory:
        if self._creative is None:
            raise RuntimeError("player has not joined")
        return self._creative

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
            entry, slot, amount, replace=replace, crafting=self._recipes, timeout=timeout,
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
        return await self._require_creative_inventory().clear_grid_slot(slot, crafting=self._recipes, timeout=timeout)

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
            crafting=self._recipes if include_crafting_grid else None,
            include_offhand=include_offhand,
        )

    @property
    def armor_slots(self) -> dict[int, object]:
        """Latest server-described armor slots; absent slots are not confirmed empty."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("bot is not joined")
        return self._inventory.armor_slots

    @property
    def offhand_item(self):
        """Latest observed offhand item, or None if the server has not described it."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("bot is not joined")
        return self._inventory.offhand_item

    def subscribe_equipment_slot_changes(
        self, callback: Callable[[EquipmentSlotChange], None], *, slot: _EquipmentSlot | None = None,
    ) -> Callable[[], None]:
        """Observe future applied armor and offhand changes during the joined session.

        The synchronous callback sees the updated equipment after each complete
        update or matched verdict. The returned unsubscribe function is idempotent.
        """
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return self._inventory.subscribe_equipment_slot_changes(callback, slot=slot)

    async def equip_armor(self, source_slot: int, armor_slot: int, *, timeout: float = 15):
        """Return the server's item-stack verdict for an inventory/armor swap."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("bot is not joined")
        return await self._inventory.equip_armor(source_slot, armor_slot, timeout=timeout)


    async def unequip_armor(
        self, armor_slot: int | Literal["head", "chest", "legs", "feet"],
        destination_slot: int | None = None, *, timeout: float = 15,
    ):
        """Return the matching BDS verdict for taking armor into inventory.

        Omit the destination to use a confirmed empty main inventory slot.
        An explicit occupied destination swaps stacks.
        """
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("bot is not joined")
        return await self._inventory.unequip_armor(
            armor_slot, destination_slot, timeout=timeout,
        )

    async def equip_offhand(self, source_slot: int, *, timeout: float = 15):
        """Equip an entire inventory stack and return the matching ItemStackResponse.

        Open the player inventory screen first. An occupied offhand swaps stacks.
        """
        self._require_inventory_enabled()
        if self._inventory is None or self._containers is None:
            raise RuntimeError("bot is not joined")
        return await self._inventory.equip_offhand(source_slot, containers=self._containers, timeout=timeout)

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
        if self._inventory is None or self._containers is None:
            raise RuntimeError("bot is not joined")
        return await self._inventory.unequip_offhand(
            destination_slot, containers=self._containers, amount=amount, timeout=timeout,
        )


    async def drop_inventory_item(self, slot: int, amount: int = 1, *, timeout: float = 15):
        """Return BDS's verdict for dropping an observed inventory stack."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return await self._inventory.drop_item(slot, amount, timeout=timeout)

    async def drop_selected_item(self, whole_stack: bool = False) -> None:
        """Submit the normal drop-key transaction for the selected hotbar item."""
        self._require_inventory_enabled()
        if self._inventory is None or self._containers is None:
            raise RuntimeError("player has not joined")
        await self._inventory.drop_selected_item(whole_stack, self._containers)

    async def use_item(self) -> None:
        """Submit use of the selected main-hand item in air."""
        self._require_inventory_enabled()
        if self._item_use is None:
            raise RuntimeError("player has not joined")
        await self._item_use.submit()

    def _require_fishing(self, *, inventory_action: bool = False) -> FishingHandler:
        session = self._session
        if self._fishing_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("fishing is disabled")
        if inventory_action:
            self._require_inventory_enabled()
        if self._fishing is None:
            raise RuntimeError("player has not joined")
        return self._fishing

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
        if self._item_use is None:
            raise RuntimeError("player has not joined")
        return self._item_use.using_item

    async def wait_for_item_cooldown(
        self, *, category: str | None = None, timeout: float | None = 15,
    ) -> ItemCooldownEvent:
        """Wait for the next server cooldown announcement matching an optional exact category.

        Read the category and starting duration in ticks from the announcement.
        Consumption completion is observed separately through consume.
        """
        if self._item_use is None:
            raise RuntimeError("player has not joined")
        return await self._item_use.wait_for_cooldown(category=category, timeout=timeout)

    async def release_using_item(self) -> None:
        """Submit release of the selected main-hand item."""
        self._require_inventory_enabled()
        if self._item_use is None:
            raise RuntimeError("player has not joined")
        await self._item_use.release()

    async def consume(self, *, timeout: float = 5) -> ItemConsumption:
        """Submit use and wait for BDS's completion and selected-slot update.

        The timeout covers position sync, submission and the server response.
        A timeout leaves the outcome unknown. Observe using_item or submit
        release_using_item separately if needed.
        """
        self._require_inventory_enabled()
        if self._item_use is None:
            raise RuntimeError("player has not joined")
        return await self._item_use.consume(timeout=timeout)

    @property
    def open_window(self) -> ContainerWindow | None:
        """Latest server-opened window, or None if closed or not yet opened."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.window

    @property
    def container_slots(self) -> dict[int, object] | None:
        """Current window slots from BDS; None until initial contents arrive."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.slots

    def subscribe_container_slot_changes(
        self, callback: Callable[[ContainerSlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe subsequent changes to container_slots in the open window.

        Use a logical slot index or None for all slots. Closing or replacing
        the window ends the subscription.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.subscribe_slot_changes(callback, slot=slot)

    @property
    def crafting_slots(self) -> dict[int, HeldItemStack] | None:
        """Return the last observed input stacks for the open crafting window."""
        return None if self._recipes is None else self._recipes.crafting_slots

    def subscribe_crafting_slot_changes(
        self, callback: Callable[[ContainerSlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Observe crafting input changes until the current window closes or changes."""
        self._require_inventory_enabled()
        if self._recipes is None:
            raise RuntimeError("player has not joined")
        return self._recipes.subscribe_crafting_slot_changes(callback, slot=slot)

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
        if self._enchanting is None:
            raise RuntimeError("player has not joined")
        return self._enchanting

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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.wait_for_virtual_open(timeout=timeout)

    async def wait_for_container_slots(self, *, timeout: float = 15) -> dict[int, object]:
        """Wait for server-reported slots of the currently open container."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.wait_for_slots(timeout=timeout)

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
        if self._containers is None or session is None:
            raise RuntimeError("player has not joined")
        return self._containers.preview_anvil(new_name, session.item_names, game_mode=self.game_mode)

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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        mode = self.game_mode
        game_type = self.protocol.binding.GameType
        if mode not in (game_type.SURVIVAL, game_type.CREATIVE):
            raise RuntimeError("anvil transactions require an observed survival or creative game mode")

        def check_game_mode():
            if self.game_mode != mode:
                raise RuntimeError("game mode changed before anvil submission")

        return await self._containers.apply_anvil(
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
        return await self._containers.apply_smithing(recipes, recipe_id, destination_slot, timeout=timeout)

    @property
    def furnace_progress(self) -> FurnaceProgress | None:
        """Read the open furnace-family window's progress, with None for unreported fields."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.furnace_progress

    async def wait_for_furnace_progress(self, *, timeout: float = 15) -> FurnaceProgress:
        """Wait for the next recognized update for the current furnace window.

        Ingredient, fuel and result are slots 0, 1 and 2 in container_slots.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.wait_for_furnace_progress(timeout=timeout)

    def subscribe_furnace_progress(self, callback: Callable[[FurnaceProgress], None]) -> Callable[[], None]:
        """Observe each supported packet for the open furnace, including repeated values.

        The subscription ends when the window closes or changes. Use the
        returned function to unsubscribe sooner.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.subscribe_furnace_progress(callback)

    @property
    def brewing_progress(self) -> BrewingProgress | None:
        """Read the open brewing stand's brew ticks and fuel units, if reported."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return self._containers.brewing_progress

    async def wait_for_brewing_progress(self, *, timeout: float = 15) -> BrewingProgress:
        """Wait for the next recognized progress report for the open brewing stand."""
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.wait_for_brewing_progress(timeout=timeout)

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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.take_from_container(
            source_slot, destination_slot, amount, timeout=timeout
        )

    async def move_inventory_item(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15
    ):
        """Split or merge a player stack and return the matching BDS verdict."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return await self._inventory.move_item(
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

    async def quick_move_window_slot(
        self, slot: int, *, area: Literal["inventory", "container"] = "inventory", timeout: float = 15,
    ) -> RangeTransferResult:
        """Shift-click an observed stack without changing the cursor in protocol 2225 survival.

        Move between storage and main inventory, or between the hotbar and
        slots 9–35 in the personal inventory. Merge first, then fill empty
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
        inventory, containers, window = self._inventory, self._containers, self.open_window
        if inventory is None:
            raise RuntimeError("player has not joined")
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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.swap_cursor(slot, timeout=timeout)

    async def swap_inventory_items(
        self, source_slot: int, destination_slot: int, *, timeout: float = 15
    ):
        """Swap player slots; return the matching BDS item-stack verdict."""
        self._require_inventory_enabled()
        if self._inventory is None:
            raise RuntimeError("player has not joined")
        return await self._inventory.swap_items(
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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.swap_items(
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
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.put_into_container(
            source_slot, destination_slot, amount, timeout=timeout
        )

    async def open_inventory_screen(self, *, timeout: float = 15) -> ContainerWindow:
        """Open the player inventory UI and await its server-created window.

        Raise RuntimeError if another player inventory open is in progress.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("bot is not joined")
        return await self._containers.open_inventory_screen(timeout=timeout)

    async def refresh_personal_inventory(self, *, timeout: float = 15) -> None:
        """Refresh main inventory and cursor content in a protocol 2225 personal inventory or workbench.

        At a workbench, also wait for all nine input slots in the player UI.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("bot is not joined")
        await self._containers.refresh_personal_inventory(timeout=timeout, crafting=self._recipes)

    async def close_container(
        self, *, timeout: float = 15, expected_window: ContainerWindow | None = None,
    ) -> ContainerWindow | None:
        """Close the active window; wait for the matching server close packet.

        With expected_window, only close that exact SDK window instance. Return
        None without closing a replacement, even if it has the same server ID.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.close_window(timeout=timeout, _expected_window=expected_window)

    async def wait_for_container_close(self, *, timeout: float = 15):
        """Observe the active window closing; return BDS's typed close packet.

        Does not send a close request. Arm before a possible server-initiated close.
        """
        self._require_inventory_enabled()
        if self._containers is None:
            raise RuntimeError("player has not joined")
        return await self._containers.wait_for_close(timeout=timeout)

    async def use_item_on(
        self, position: tuple[int, int, int], face: int = 1,
        click_pos: tuple[float, float, float] | None = None,
    ) -> None:
        """Submit one main-hand click at a block face and optional block-local point.

        Returns after sending the input. Observe the relevant server effect separately.
        An unresolved click on the same door or fence gate reserves that passage.
        """
        self._require_inventory_enabled()
        containers, blocks = self._containers, self._blocks
        if containers is None or blocks is None:
            raise RuntimeError("player has not joined")
        await self.wait_for_position_sync()
        await containers.click_block(position, blocks, face=face, click_pos=click_pos)

    async def open_wooden_door(
        self, lower: tuple[int, int, int], *, timeout: float = 5,
    ) -> Literal["already_open", "opened", "unconfirmed"]:
        """Observe or open a known, dry wooden door without toggling an open door.

        Pass the lower half. To open a closed door, first aim at either half
        and use an observed empty main hand. No aiming, movement, or terrain
        request is performed here. Protocol 2259 supports verified dry oak pairs.
        This action does not own navigation.

        "opened" requires a matching server block change after one submitted
        click; "already_open" needs no click. Neither result proves passage
        or excludes concurrent server-side interactions. "unconfirmed" may
        mean a click was submitted: there is no automatic retry.
        """
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("door opening requires a positive finite timeout")
        blocks, inventory, containers, session, movement = (
            self._blocks, self._inventory, self._containers, self._session, self._movement,
        )
        if blocks is None or session is None:
            raise RuntimeError("player has not joined")

        def current():
            if (self._blocks is not blocks or self._session is not session or self._movement is not movement
                    or self._owned_dry_session is not None or self.session_end is not None
                    or blocks._closed or blocks.dimension_id != dimension
                    or self._inventory is not inventory or self._containers is not containers):
                return None
            state = _read_passage(blocks, lower, direct=True)
            return state if state is not None and len(state.parts) == 2 else None

        def empty_hand(selection=None):
            if (inventory.held_item.predicted_count is not None
                    or blocks.mining_target is not None or self._navigation_passage_permission() is False):
                return False
            return _observed_empty_passage_hand(inventory, self._navigation_inventory_slot,
                                                selection=selection)

        dimension = blocks.dimension_id
        before = current()
        if before is None:
            return "unconfirmed"
        if before.opened:
            return "already_open"
        if inventory is None or containers is None or movement is None or not empty_hand():
            return "unconfirmed"

        watch = None
        def observed_external_open():
            state = current()
            return state is not None and state.opened and before.matches_toggle(state)

        try:
            async with asyncio.timeout(timeout):
                await self.wait_for_position_sync(timeout)
                if observed_external_open():
                    return "already_open"
                if current() != before or not empty_hand():
                    return "unconfirmed"
                reach = blocks.ordinary_block_use_selection_range
                hit = self.raycast_block(max_distance=reach)
                x, y, z = lower
                if (hit.status != "hit" or hit.dimension_id != dimension
                        or hit.position not in (lower, (x, y + 1, z)) or hit.face not in range(6)
                        or hit.click_pos is None or hit.distance is None or not 0 < hit.distance <= reach
                        or not blocks._use_position_in_range(movement.input_position, hit.position)):
                    return "unconfirmed"
                watch = _PassageObservation(blocks, lower, 2, self._navigation_passage_permission)
                revision = watch.revision
                eye = movement.input_position
                selection = inventory.selected_slot, inventory.selection_revision
                watch.arm(before)
                owner = asyncio.current_task()

                def before_send():
                    if owner is not None and owner.cancelling():
                        raise asyncio.CancelledError
                    if (current() != before or watch.revision != revision or movement.input_position != eye
                            or not empty_hand(selection) or self.raycast_block(max_distance=reach) != hit):
                        raise _PassageClickUnavailable("wooden door opening changed before submission")
                    watch.submitted = True

                await containers.click_block(hit.position, blocks, face=hit.face, click_pos=hit.click_pos,
                                             _before_send=before_send, _passage_owner=watch)
                receipt = await asyncio.shield(watch.receipt)
                if (receipt is not None and receipt[0].opened and before.matches_toggle(receipt[0])
                        and watch.revision == receipt[1] and current() == receipt[0]):
                    return "opened"
        except _PassageClickUnavailable:
            # Another actor may have already opened the door before this
            # attempt reached the wire. In that case we did not toggle it.
            if (watch is None or not watch.submitted) and observed_external_open():
                return "already_open"
        except TimeoutError:
            pass
        finally:
            if watch is not None:
                watch.release()
        return "unconfirmed"

    async def place_block(
        self, against: tuple[int, int, int], *, face: int,
        expected_runtime_id: int | None = None, expected_block_name: str | None = None,
        replace: bool = False, click_pos: tuple[float, float, float] | None = None, timeout: float = 15,
    ) -> PlacementResult:
        """Attempt survival placement with one click on ``against``.

        By default, the target is observed air adjacent to the support face.
        Clicking observed vanilla short grass requires ``replace=True``,
        which targets the clicked cell. A failed target precondition sends no click.

        Supply exactly one expected value, a runtime ID from this session or
        a fully qualified vanilla block name. Name matching resolves the
        target's newly observed main-layer ID using the trusted vanilla palette.
        The target change and the selected slot's one-item decrease are independent
        server observations. Identifying who placed the block requires separate evidence.
        """
        self._require_inventory_enabled()
        containers, blocks, creative = self._containers, self._blocks, self._creative
        if containers is None or blocks is None or creative is None:
            raise RuntimeError("player has not joined")
        driver = self._owned_dry_session
        options = dict(face=face, expected_runtime_id=expected_runtime_id, expected_block_name=expected_block_name,
                       replace=replace, click_pos=click_pos, timeout=timeout)
        if driver is not None and driver.has_predicted_placement():
            result = await driver.place_predicted(
                containers, blocks, creative, against, self._navigation_inventory_slot,
                lambda: not self._navigation_edit_permission_denied("place"), **options)
        else:
            result = await observe_placement(
                containers, blocks, creative, against, **options,
                _validate_click=None if driver is None else driver.allows_ordinary_input,
            )
        if self._blocks is blocks:
            self._notify_placement_completion(result, self._placement_completion_observers,
                                              "placement completion observer failed")
        return result

    @property
    def ordinary_placement_selection_range(self) -> float:
        """Default selection range for an ordinary placement plan in this session.

        Observed Survival on protocols 2225 and 2259 uses the native Touch
        block selection limit of 6.7. Other modes/protocols retain 5.0.
        A valid selection is not a server placement or inventory receipt.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.ordinary_placement_selection_range

    def _notify_placement_completion[Result: PlacementResult | EntityPlacementResult](
        self, result: Result, observers: dict[object, tuple[Callable[[Result], None], bool]], error_message: str,
    ) -> None:
        creative = isinstance(result, EntityPlacementResult) and result.reason == "creative_observations_complete"
        if not observers or (result.reason != "observations_complete" and not creative):
            return
        # The reader can finish before its done callback clears the observers.
        state = self._get_session_end_state()
        if state is None or state.result is not None:
            return
        for key, (callback, include_creative) in tuple(observers.items()):
            if key not in observers or (creative and not include_creative):
                continue
            try:
                callback(result)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": error_message, "exception": error, "callback": callback,
                })

    def subscribe_placement_completions(self, callback: Callable[[PlacementResult], None]) -> Callable[[], None]:
        """Observe future complete results from this Bot's ``place_block`` in the joined session.

        The synchronous callback receives the same immutable result just before
        the action returns, once the target change and the selected stack's
        one-item decrease have both been observed. Those observations establish
        no server attribution. The returned function unsubscribes and can be
        called repeatedly. Registrations end with the session.
        """
        return self._subscribe_placement_completion(callback, lambda bot: bot._placement_completion_observers)

    def _subscribe_placement_completion[Result](
        self, callback: Callable[[Result], None],
        observers: Callable[["Bot"], dict[object, tuple[Callable[[Result], None], bool]]],
        *, include_creative: bool = False,
    ) -> Callable[[], None]:
        self._require_inventory_enabled()
        state = self._get_session_end_state()
        if self._session is None or state is None:
            raise RuntimeError("player has not joined")
        if state.result is not None:
            raise ConnectionError("placement completion subscription stream is closed")
        key = object()
        observers(self)[key] = (callback, include_creative)
        owner_ref = ref(self)

        def unsubscribe() -> None:
            owner = owner_ref()
            if owner is not None:
                observers(owner).pop(key, None)

        return unsubscribe

    async def fill_water_bucket(
        self, position: tuple[int, int, int], *, timeout: float = 15,
    ) -> WaterBucketFillResult:
        """Click an observed main-layer water source once with a selected empty bucket in Survival.

        Aim at the source before calling. With stacked buckets, an observed empty
        main inventory slot is required and the server chooses the destination.
        The result preserves independent observations of source removal, the
        selected slot's change, and the water bucket's destination. Those server
        effects carry no request ID linking them to the click. On cancellation,
        the exception's ``placement_progress`` holds the observations so far.
        """
        self._require_inventory_enabled()
        session = self._session
        containers, blocks, creative = self._containers, self._blocks, self._creative
        if session is None or containers is None or blocks is None or creative is None:
            raise RuntimeError("player has not joined")
        return await observe_water_bucket_fill(containers, blocks, creative, lambda: session.item_registry,
                                               position, timeout=timeout)

    async def place_entity(
        self, position: tuple[int, int, int], *, face: int = 1, timeout: float = 15,
    ) -> EntityPlacementResult:
        """Place a supported held item with one click on observed terrain.

        On protocol 2225, Creative and Survival use the same item, face,
        surface, and clearance rules for the supported spawn eggs below.
        Other Creative placements use face ``1``. Armor stands use dry
        stone tops with observed clearance. In Survival on protocol 2225,
        they also accept dry oak plank and dirt tops.
        End crystals need obsidian or bedrock with the same clearance.
        Creative supports all 22 boats and rafts on source water and the
        open dry floors described below. Plain,
        chest, and hopper minecarts use ordinary straight ``minecraft:rail``
        with ``rail_direction`` of ``0`` or ``1``, or powered east-west
        ``minecraft:golden_rail`` with ``rail_direction=1`` and
        ``rail_data_bit=1``.
        Completion observes a matching initial spawn and a full 36-slot main
        inventory packet repeating the submitted stack.

        In Survival, plain, chest, and hopper minecarts use ordinary, powered,
        activator, or inactive detector rails.

        In Survival and Creative on protocol 2225, all 22 boats and rafts use the
        center of an open, dry stone or packed ice top with an observed level
        2-by-2 floor extending east and south from the clicked block, air
        in both layers directly above it, and clear surrounding collision.
        In Survival, a plain oak boat on dry stone also allows one upper or lower
        ``minecraft:smooth_stone_slab`` directly above the southeast corner.
        An upper slab keeps the open-floor spawn position. A lower slab
        requires two more level, dry stone blocks immediately west of the
        floor and changes the initial spawn's X offset to ``0.3`` from the
        clicked block. The rest of the footprint and surrounding collision
        checks still apply.

        Cow, pig, zombie, and villager eggs use stone, grass block, dirt, or
        oak plank tops, or horizontal stone faces with observed clearance.
        Ordinary protocol 2225 land eggs on stone tops check two air cells
        directly above the stone. Creaking, enderman, and wither skeleton eggs
        require three air cells in the center column. Camel, camel husk, iron
        golem, and ravager eggs check a centered 3-by-3-by-3 volume for air.
        In Survival and Creative, camels, iron golems, and ravagers allow
        one neighboring stone at spawn-foot height in a cardinal direction.
        The predicted center is half the actor's width from that stone face.
        Both layers of the volume and layer 1 of the clicked stone must be
        observed. Allow room for wider mobs beyond the checked
        cells. Cod, salmon, and tropical fish eggs use a stone top under one
        or two cells of source water. Cod also accepts one cell of horizontally
        flowing water at liquid depth 1. The water column needs air above it
        and a clear second layer throughout. Survival completion records the
        matching initial spawn position and a one-item decrease in the selected
        slot, even if the actor moves before both observations arrive.
        """
        return await self._place_entity(position, EntityPlacementResult, face=face, timeout=timeout)

    async def place_oak_boat(
        self, position: tuple[int, int, int], *, timeout: float = 15,
    ) -> BoatPlacementResult:
        """Click observed source water once while holding an oak boat in Survival.

        The result reports a new boat spawn at the click point and a one-item
        decrease in the selected slot, when each is observed after submission.
        These server observations carry no request ID linking them to the click.
        """
        return await self._place_entity(position, BoatPlacementResult, timeout=timeout)

    async def _place_entity[Result: EntityPlacementResult](
        self, position: tuple[int, int, int], result_type: type[Result], *, face: int = 1, timeout: float,
    ) -> Result:
        self._require_inventory_enabled()
        session = self._session
        containers, blocks, creative, entities = self._containers, self._blocks, self._creative, self._entities
        if session is None or containers is None or blocks is None or creative is None or entities is None:
            raise RuntimeError("player has not joined")
        result = await observe_entity_placement(
            containers, blocks, creative, entities, lambda: session.item_registry, position,
            result_type=result_type, face=face, timeout=timeout,
        )
        if self._session is session:
            self._notify_placement_completion(result, self._entity_placement_completion_observers,
                                              "entity placement completion observer failed")
        return result

    def subscribe_entity_placement_completions(
        self, callback: Callable[[EntityPlacementResult], None], *, include_creative: bool = False,
    ) -> Callable[[], None]:
        """Observe complete results from this Bot's entity placements in the joined session.

        The synchronous callback receives the same immutable result once before
        a successful Survival ``place_entity`` or ``place_oak_boat`` call returns
        with a matching spawn and a selected slot decrease. Set
        ``include_creative=True`` to also receive ``place_entity`` completions
        in Creative, including supported boats, rafts, and minecarts. These
        require a matching initial spawn and a full 36-slot main inventory
        report of the unchanged stack. The observations carry no server attribution.
        The returned unsubscriber can be called repeatedly. Registrations end
        with the session.
        """
        return self._subscribe_placement_completion(
            callback, lambda bot: bot._entity_placement_completion_observers, include_creative=include_creative,
        )

    async def open_container(
        self, position: tuple[int, int, int], *, face: int = 1, timeout: float = 15,
        expected_type: Literal["WORKBENCH"] | None = None, anchor_input: bool = False,
    ) -> ContainerWindow:
        """Use a block and wait for the server's container-open response.

        On protocol 2225, request an announced but unobserved target section
        within the opening timeout before clicking. No click is retried.
        Set expected_type="WORKBENCH" to require an idle container session and
        an observed crafting table. Return the installed window instance or
        fail if a different window opens. Pass that instance to close_container(expected_window=...).
        With anchor_input=True, the scoped ingredient and grid craft methods
        also require the opening input origin, dry support and target sightline.
        """
        self._require_inventory_enabled()
        if self._containers is None or self._blocks is None:
            raise RuntimeError("player has not joined")
        if expected_type not in (None, "WORKBENCH"):
            raise ValueError("expected_type must be WORKBENCH or None")
        return await self._containers.open(
            position, self._blocks, face=face, timeout=timeout, _observe_target=True,
            _expected_type=expected_type, _anchor_input=anchor_input,
        )

    @property
    def ordinary_block_use_selection_range(self) -> float:
        """Face selection range for ordinary block use, before the BlockPos check."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.ordinary_block_use_selection_range

    def block_use_in_range(self, position: tuple[int, int, int], point: tuple[float, float, float],
                           *, eye: tuple[float, float, float] | None = None, placement: bool = False) -> bool:
        """Check a clicked block and world-space hit point from the input or planned eye.

        Pass the support block and placement=True for placement. Check visibility and server effects separately.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.block_use_in_range(position, point, eye=eye, placement=placement)

    @property
    def ordinary_chest_selection_range(self) -> float:
        """Chest face budget. Survival also checks the integer chest position."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.ordinary_chest_selection_range

    async def open_entity_container(self, runtime_id: int, *, timeout: float = 15) -> ContainerWindow:
        """Open an observed chest minecart, hopper minecart, chest watercraft,
        horse, donkey, mule, or adult tamed llama.

        For chest watercraft, horses, donkeys, mules, and llamas, submit
        set_sneaking(True) and keep the observed main hand empty.
        Open horse, donkey, mule, and llama equipment on foot.
        The click waits for server-reported sneaking within the same timeout.
        The method leaves your pose alone.
        Return the matching server-opened window. Use wait_for_container_slots
        for its contents. A horse opened through this method supports single-item
        transfers of a saddle in slot 0 or horse armor in slot 1. Equipment transfers
        use take_from_container() or put_into_container().
        A complete donkey or mule window with a declared saddle slot also supports
        single-item saddle transfers in slot 0. Full 16-slot contents on a donkey
        or mule with a chest allow splitting or merging stacks between cargo
        slots 1–15 and main inventory through those same methods.
        A complete llama window with a declared carpet slot supports single-carpet
        transfers through those methods at slot 0. A chested llama with a
        complete strength-based layout also supports transfers at cargo slots
        1 through the last observed slot.
        Chest watercraft and hopper minecart transfers require matching
        27-slot and 5-slot windows, respectively.
        """
        self._require_inventory_enabled()
        if self._containers is None or self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._containers.open_entity(runtime_id, self._entities, timeout=timeout)

    @property
    def mining_target(self) -> MiningTarget | None:
        """The active held target; block changes are observed separately."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.mining_target

    @property
    def ordinary_mining_selection_range(self) -> float:
        """Selection limit for ordinary collection and digging plans.

        Reported Survival uses the direct Touch mining selection range.
        Creative and unknown modes retain the conservative ordinary planning
        limit, rather than extrapolating direct selection to unverified plans.
        A selection does not guarantee a server break or pickup.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.ordinary_mining_selection_range

    def mining_face(self, position: tuple[int, int, int]) -> MiningFaceResult:
        """Sample visible mining faces within reach of the current input eye.

        The query sends no packets and keeps the current aim. A finite search
        with no hit yields no_sample unless observed geometry proves exclusion.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.mining_face(position)

    def can_mine_block(self, position: tuple[int, int, int]) -> bool | None:
        """Check cached conditions for an ordinary break with automatic aim.

        Survival checks supported materials and geometry. On the protocol 2225
        vanilla palette, creative checks dry, grounded attempts on plain dirt
        and obsidian with an empty hand, or plain dirt with a diamond sword.
        True confirms the supported conditions. False means the known block,
        geometry or hand rules out the attempt. Unverified conditions return None,
        including creative targets outside the current automatic aim range.
        The query keeps the current aim and sends no packets. Drops and completion
        depend on the server.
        """
        position = _mining_position(position)
        blocks, session = self._blocks, self._session_end_state
        if blocks is None or session is None or session.result is not None:
            return None
        mode = self.game_mode
        if mode == GameType.SURVIVAL:
            return blocks.can_mine_block(position)
        if mode == GameType.CREATIVE:
            size = self._player_state._collision_size if self._player_state is not None else (None, None)
            return blocks.can_mine_block(position, creative=True, creative_hand=self._creative_mining_hand(),
                                         creative_size=size)
        return None

    def _creative_mining_hand(self) -> Literal["minecraft:air", "minecraft:diamond_sword"] | None:
        player, inventory = self._player_state, self._inventory
        if (self.protocol.number != 2225 or player is None or inventory is None
                or player._closed or player._disconnected or player.is_dead):
            return None
        abilities = player.abilities
        mine = 1 << int(self.protocol.binding.AbilitiesIndex.MINE)
        if (not (abilities.abilities_set & abilities.ability_values & mine) or player._observed_flying is not False
                or player.flight_target(require_permission=False)[0] is not False):
            return None
        slot = inventory.selected_slot
        held = inventory._known_main_transfer_slot(slot)
        if not (inventory._has_confirmed_selection(slot, held)
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(held))):
            return None
        if held.id == 0:
            return "minecraft:air"
        registry = self.item_registry
        if registry is not None and registry.name_for_id(held.id) == "minecraft:diamond_sword":
            return "minecraft:diamond_sword"
        return None

    def estimate_mining_ticks(self, position: tuple[int, int, int]) -> int | None:
        """Estimate nominal break ticks for the current hand and observed block.

        Requires a supported vanilla protocol 2225 block and a stationary,
        grounded survival stance. Dry estimates support applicable Efficiency
        I–V and either no observed status effects or only Haste I.
        A tool with Efficiency I–V can also have Unbreaking I–III.
        With a confirmed unenchanted tool that qualifies for drops, dry
        estimates also support Haste II–III, Mining Fatigue I–III, and Haste
        I–III combined with Mining Fatigue I–III. Each effect in these cases
        needs a current report for the local player.

        Fully submerged estimates require a verified vanilla hashed palette,
        a confirmed still source-water pool with known support, an unenchanted
        tool that qualifies for drops, and a confirmed empty head slot or iron
        helmet. The head slot needs a current server description and no
        unsettled equipment request. An empty head slot or a plain iron
        helmet divides speed by five. An iron helmet with only Aqua Affinity I
        uses the dry speed. Haste and Mining Fatigue I–III, alone or together,
        also require current local effect reports and a nonzero encoded
        progress rate. All applicable speed factors apply before rounding.

        Unknown conditions yield None. The query sends no packets and
        preserves the current aim and mining target. Nominal ticks assume
        the observed conditions persist and are separate from server
        completion ticks and network latency.
        """
        position = _mining_position(position)
        tools, session = self._harvest_tools, self._session_end_state
        if tools is None or session is None or session.result is not None:
            return None
        return tools.estimate_mining_ticks(position)

    def subscribe_mining_events(self, callback: Callable[[MiningEvent], None]) -> Callable[[], None]:
        """Observe mining outcomes on this session's event loop and return an unsubscribe callback.

        Completion reports observed air at the target, regardless of what broke
        it. Creative finish observes a matching update for up to 15 seconds.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return self._blocks.subscribe_mining_events(callback)

    async def start_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Begin holding an observed target; return its submitted client tick."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.start_mining(position, face=face)

    async def continue_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Continue holding this block or release the old target and start this one."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.continue_mining(position, face=face)

    async def stop_mining(self) -> int | None:
        """Stop the active break or release held input, returning the release tick if sent."""
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.stop_mining()

    async def finish_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Submit an instant break in confirmed creative mode; return the input tick."""
        self._require_inventory_enabled()
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.finish_mining(position, face=face)

    async def mine_block(
        self, position: tuple[int, int, int], *, face: int | None = 1, timeout: float = 15,
        replace_current: bool = False, allow_source_water: bool = False,
    ) -> BlockUpdate:
        """Mine until a server block update.

        Face None selects and aims at a visible mining face without moving.
        Raise MiningFaceUnavailable if automatic selection cannot submit START.
        Pass replace_current=True to take over an active break after its release.
        Raise MiningAborted if a stop or replacement wins before the matching update.
        Pass allow_source_water=True to also accept same-cell primary-layer source
        water for the verified initial states in a vanilla protocol 2225 hashed world.

        If the final mining release enters the transport but does not return
        successfully, the exception has `mining_release_unconfirmed=True`.
        Reconnect before mining again. If this attempt already accepted a
        matching update, the same exception also carries a `break_receipt`
        (BlockUpdate). This is not confirmation that the release was applied.
        """
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.mine_block(
            position, face=face, timeout=timeout, replace_current=replace_current,
            allow_source_water=allow_source_water, _commit_start_at_transport=True,
        )

    async def collect_block(
        self, position: tuple[int, int, int], *, ticks: int = 160,
        search_radius: int = 8, timeout: float = 15,
    ) -> BlockCollection:
        """Approach an observed block, equip a tool and try one break and pickup.

        Return the evidence available when the attempt ends. Collection
        requires a matching drop, pickup by this player and a confirmed main
        inventory increase. The approach uses the given moving-frame budget
        and search radius. Timeout applies to equipment waits and to the
        combined break and pickup observation. Reconnect before mining again
        if mining_release_unconfirmed is set; pickup evidence remains valid.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        return await self._block_collector.collect(
            position, ticks=ticks, search_radius=search_radius, timeout=timeout,
        )

    async def collect_target_at_stance(
        self, target: MiningTarget, *, stand_position: tuple[int, int, int],
        expected_item_id: int, timeout: float = 15,
    ) -> BlockCollection:
        """Try one fixed-face break and passive pickup from a dry standing cell.

        The current client stance must still match before mining START.
        This call does not approach the block or follow the drop. A collected
        result requires one identified drop of the registered expected item,
        an own pickup receipt and matching observed main-inventory gain.
        Client stance checks are not a fresh server position acknowledgement.
        Reconnect before mining again if mining_release_unconfirmed is set.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        if not isinstance(target, MiningTarget):
            raise TypeError("target must be a MiningTarget")
        if type(target.face) is not int or not 0 <= target.face <= 5:
            raise ValueError("mining face must be an integer from 0 to 5")
        if (type(expected_item_id) is not int or not expected_item_id
                or self.item_registry is None or self.item_registry.name_for_id(expected_item_id) is None):
            raise ValueError("expected_item_id must be a registered nonzero network item ID")
        return await self._block_collector.collect_target_at_stance(
            target, stand_position=stand_position, expected_item_id=expected_item_id, timeout=timeout,
        )

    async def collect_targets(
        self, positions: Iterable[tuple[int, int, int]], *, count: int | None = None,
        ticks: int = 160, search_radius: int = 8, timeout: float = 15, tool_chest: HarvestToolChest | None = None,
        tool_chests: Sequence[HarvestToolChest] | None = None, storage: CollectionStorage | None = None,
        additions: CollectionTargetQueue | None = None, target_start_timeout: float | None = None,
        pickup_wait_timeout: float | None = None, break_start_timeout: float | None = None,
        drop_follow_start_timeout: float | None = None, work_timeout: float | None = None,
    ) -> BlockCollectionBatch:
        """Collect unique targets in input order, up to count.

        Apply the movement and wait budgets to each target. Stop at the first
        result whose status is not collected or whose mining release is
        unconfirmed. An exception can carry known progress in its
        collection_progress attribute.

        A finite, nonnegative target_start_timeout caps when another target
        may start. Waiting for another collection counts toward the cutoff,
        but the call may still wait for the lock or a started target to finish.
        This does not change the per-target timeout.
        Unattempted positions stay in positions, with no result for them.
        The target queue stops admitting additions after the same cutoff.

        A finite, nonnegative pickup_wait_timeout sets a cutoff from the start
        of the call for passively waiting on pickup receipts after mining.
        At that cutoff, return the evidence already observed. It does not
        shorten the break, a release, an active follow or a storage operation.
        Pair it with target_start_timeout to stop starting targets at expiry.

        A finite, nonnegative break_start_timeout limits when a mining START
        may enter the transport, measured from this call's entry. It does not
        bound delivery to the server. A refused attempt reports
        break_start_timeout; a START already submitted can finish normally.
        This cutoff is independent of target admission and passive pickup
        waiting. It does not interrupt an in-progress approach, tool change,
        pickup, or release, or guarantee the batch's return time.

        A finite, nonnegative drop_follow_start_timeout sets a cutoff from
        call entry for the first directed input of each ordinary pickup follow
        to enter the transport, not for delivery to the server. It does not
        cancel an already-started follow, shorten passive pickup waiting, or
        limit storage navigation or transfers.

        A finite, nonnegative work_timeout is an alternative to the four
        phase cutoffs above, measured from call entry including queueing.
        It stops new targets or mining STARTs, caps passive pickup waiting,
        and stops submitting directed inputs for an ordinary drop follow.
        It does not cut short releases, an already submitted break, approach,
        equipment or storage work. The per-target timeout still applies;
        this is not a batch return or server delivery deadline. Do not
        combine it with individual phase cutoffs.

        Pass a fresh additions queue to admit more coordinates during this
        call. Initial and added targets share the count limit. Admitting a
        coordinate snapshots its current block and includes it in positions.

        With tool_chest, a confirmed inventory shortage can trigger one trip
        to the specified chest for that target, then a return to the target.
        Each leg gets the same movement budget. See the target result's
        tool_acquisition for the chest and transfer evidence.

        Alternatively, pass tool_chests to try a sequence in order. A
        confirmed shortage in a closed chest or an unreachable approach
        before clicking permits the next attempt. Read tool_refill_attempts
        for the sequence of outcomes on each target.

        With storage, a sole live drop blocked by a fully observed inventory
        can trigger one trip to store an authorized stack. The next target
        requires a complete transfer, matching close and confirmed pickup
        of the original drop. Read storage_attempt for the target's evidence.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        return await self._block_collector.collect_targets(
            self, positions, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage, additions=additions,
            target_start_timeout=target_start_timeout, pickup_wait_timeout=pickup_wait_timeout,
            break_start_timeout=break_start_timeout, drop_follow_start_timeout=drop_follow_start_timeout,
            work_timeout=work_timeout,
        )

    async def collect_by_count(
        self, names: str | int | Iterable[str] | Iterable[int], *, item_id: int, count: int,
        radius: int = 16, refresh_candidates: bool = False, ticks: int = 160, search_radius: int = 8, timeout: float = 15,
        tool_chest: HarvestToolChest | None = None, tool_chests: Sequence[HarvestToolChest] | None = None,
        storage: CollectionStorage | None = None,
    ) -> CountedBlockCollection:
        """Collect a positive count of one item from nearby observed matching blocks.

        Snapshot candidates in distance order. Pass refresh_candidates=True
        to check the same starting sphere for new coordinates after each
        exhausted batch. The check uses cached observations and ends when
        there are no new candidates. Skip a changed block only before START
        in the same world generation. Stop on other failures.
        The result counts confirmed main-inventory gains for item_id and can
        exceed count. Exceptions carry known collection_progress.

        Pass tool_chest or tool_chests to enable the same shortage refills as
        collect_targets. A change during an unsettled ordered refill ends
        the batch. Pass storage to free space as in collect_targets.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        return await self._block_collector.collect_by_count(
            self, names, item_id=item_id, count=count, radius=radius, refresh_candidates=refresh_candidates, ticks=ticks,
            search_radius=search_radius, timeout=timeout, tool_chest=tool_chest, tool_chests=tool_chests,
            storage=storage,
        )

    async def collect_vein_by_count(
        self, seed: tuple[int, int, int], *, item_id: int, count: int, max_blocks: int = 100,
        max_distance: int = 16, flood_radius: int = 1, ticks: int = 160,
        search_radius: int = 8, timeout: float = 15, tool_chest: HarvestToolChest | None = None,
        tool_chests: Sequence[HarvestToolChest] | None = None, storage: CollectionStorage | None = None,
    ) -> CountedBlockCollection:
        """Collect a positive count of one item from an observed block vein.

        Snapshot the candidates in find_block_vein order and attempt known
        matches even when search_complete is false. Count confirmed
        main-inventory gains for item_id, including a pickup that exceeds
        count. Each attempt requires a finite positive timeout. Exceptions
        carry known collection_progress.

        Pass tool_chest or tool_chests to enable the same shortage refills as
        collect_by_count. Pass storage to free space as in collect_targets.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        if timeout is None or not 0 < timeout < inf:
            raise ValueError("collection timeout must be finite and positive")
        return await self._block_collector.collect_vein_by_count(
            self, seed, item_id=item_id, count=count, max_blocks=max_blocks, max_distance=max_distance,
            flood_radius=flood_radius, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage,
        )

    async def collect_mixed_targets(
        self, targets: Iterable[tuple[int, int, int] | EntityState], *, count: int | None = None,
        ticks: int = 160, search_radius: int = 8, timeout: float = 15,
    ) -> MixedCollectionBatch:
        """Collect block coordinates and observed item actors in the supplied order.

        At admission, a drop snapshot's two IDs select the current observed item.
        Each subsequent pickup is bound to that instance. The batch stops at
        the first unsuccessful target or unconfirmed mining release. Exceptions
        carry known collection_progress.
        """
        self._require_inventory_enabled()
        if self._block_collector is None:
            raise RuntimeError("player has not joined")
        return await self._block_collector.collect_mixed_targets(
            targets, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
        )

    def _ordinary_mining_effect(self) -> Literal["no_observed_effect", "haste_i"] | None:
        effects = self._ordinary_mining_effects()
        if effects is None:
            return None
        if not effects:
            return "no_observed_effect"
        if len(effects) == 1 and (effects[0].id, effects[0].amplifier) == (3, 0) and effects[0].duration_ticks > 0:
            return "haste_i"
        return None

    def _ordinary_mining_effects(self) -> tuple[PlayerEffect, ...] | None:
        state = self._player_state
        if (not self._ordinary_survival_actions_supported() or self.game_mode != GameType.SURVIVAL
                or state is None or state._closed or state._disconnected or state.is_dead
                or state.abilities.flying is not False or state.flight_target(require_permission=False)[0] is not False):
            return None
        width, height = state._collision_size
        if (width is None or height is None or not isclose(width, 0.6, abs_tol=.001)
                or not isclose(height, 1.8, abs_tol=.001)):
            return None
        return state.status_effects()

    def best_harvest_tool(
        self, position: tuple[int, int, int], *, require_harvest: bool = True, requested_drop_id: int | None = None,
        prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        """Rank vanilla tools for the observed block without sending packets.

        By default only tools that can harvest the block are eligible. Pass
        require_harvest=False to rank ordinary breaking progress, including
        choices that yield no drop. Pickaxes, axes, shovels, hoes and shears
        receive the Efficiency I–V bonus where their base speed exceeds bare
        hands. The returned speed_multiplier is the base speed.
        With confirmed dry, grounded survival input and Haste I, retain the
        observed eligible held tool if it and the best tool both break on the
        first tick under the known vanilla rules.
        Pass prefer_held_on_tie=True to prefer a confirmed held stack when
        its effective score and harvest eligibility tie the best choice. With
        no observed effects, it also retains a qualifying iron shovel on dirt
        when both iron shovels can break the observed block on the first tick
        in confirmed dry, grounded survival.
        A requested_drop_id must be a current session item ID. It restricts
        selection to tools supported for that drop from the observed block and
        requires require_harvest=True and prefer_held_on_tie=False.
        Bare hands have item_name=None. An absent candidate, unknown block or
        drop combination, or protocol other than 2225 returns None.
        """
        self._require_inventory_enabled()
        if requested_drop_id is not None and not require_harvest:
            raise ValueError("requested_drop_id requires require_harvest=True")
        if requested_drop_id is not None and prefer_held_on_tie:
            raise ValueError("prefer_held_on_tie requires requested_drop_id=None")
        if self._harvest_tools is None:
            raise RuntimeError("player has not joined")
        return self._harvest_tools.best(
            position, require_harvest=require_harvest, requested_drop_id=requested_drop_id,
            prefer_held_on_tie=prefer_held_on_tie,
        )

    async def equip_harvest_tool(
        self, position: tuple[int, int, int], *, timeout: float = 15, require_harvest: bool = True,
        requested_drop_id: int | None = None, prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        """Select the best tool or an empty hand for the observed block.

        The ranking and options are the same as for
        best_harvest_tool. Await inventory transfers if needed and close any
        inventory screen opened for the transfer. The returned slot is the
        requested hotbar slot.
        An ordinary selection already confirmed with the same stack sends no
        equipment packet.
        Return None when no candidate or usable slot is known. A changed stack
        or a rejected or unconfirmed transfer raises RuntimeError, except that
        a requested drop returns None when the observed target or tool changes
        before a write or while finalizing the selection. An invalidated write
        is skipped. Any already confirmed transfer remains applied. Each server
        wait uses timeout.
        """
        self._require_inventory_enabled()
        if requested_drop_id is not None and not require_harvest:
            raise ValueError("requested_drop_id requires require_harvest=True")
        if requested_drop_id is not None and prefer_held_on_tie:
            raise ValueError("prefer_held_on_tie requires requested_drop_id=None")
        if self._harvest_tools is None:
            raise RuntimeError("player has not joined")
        return await self._harvest_tools.equip(
            position, timeout=timeout, require_harvest=require_harvest,
            requested_drop_id=requested_drop_id, strict_drop=True, _keep_equipped=True,
            prefer_held_on_tie=prefer_held_on_tie,
        )

    async def place_against(
        self, against: BlockUpdate | BlockObservation, *, face: int = 1,
        slot: int = 0, click_pos: tuple[float, float, float] | None = None,
    ) -> int:
        self._require_inventory_enabled()
        if self._blocks is None:
            raise RuntimeError("player has not joined")
        return await self._blocks.place_against(against, face=face, slot=slot, click_pos=click_pos)

    @property
    def managed_chat_enabled(self) -> bool | None:
        """Server-advertised chat mode, or None when the player is not joined."""
        return None if self._chat_sender is None else self._chat_sender.managed_chat_enabled

    async def send_chat(self, message: str) -> None:
        """Submit a chat packet; server delivery is not implied."""
        if self._chat_sender is None:
            raise RuntimeError("player has not joined")
        await self._chat_sender.send(message)

    async def send_whisper(self, recipient: str, message: str) -> None:
        """Submit a private chat command addressed to one literal player name."""
        if self._chat_sender is None or self._session is None:
            raise RuntimeError("player has not joined")
        await self._chat_sender.send_whisper(
            recipient, message, player_uuid=self.identity.uuid,
            player_unique_id=self._session.player_unique_id,
        )

    async def wait_for_chat(self, *, author: str | None = None, timeout: float = 15) -> ChatMessage:
        """Wait for a new player chat relayed by the server."""
        return await self._require_chat().wait_for_message(author=author, timeout=timeout)

    def subscribe_chat(
        self, callback: Callable[[ChatMessage], None], *, author: str | None = None,
    ) -> Callable[[], None]:
        """Observe chat entries in order and return an idempotent unsubscribe."""
        return self._require_chat().subscribe_message(callback, author=author)

    async def wait_for_text(
        self, *, kind: TextPacketType | None = None, author: str | None = None,
        message: str | Pattern[str] | None = None, timeout: float = 15,
    ) -> TextEvent:
        """Wait for the next matching server TextPacket or managed ChatPacket after the wait starts.

        Match the projected message field, which uses visible text for managed
        chat. Strings compare the entire field and regexes search it.
        """
        return await self._require_chat().wait_for_text(kind=kind, author=author, message=message, timeout=timeout)

    async def wait_for_message(
        self, *matchers: str | Pattern[str] | Sequence[str | Pattern[str]], timeout: float = 15,
        include_text_objects: bool = False, locale: str | None = None, translations: TextTranslations | None = None,
    ) -> str:
        """Wait for the first matching incoming text with a supported format.

        Strings match the entire text. Compiled regular expressions search within it.
        A sequence supplies alternative matchers.
        Set include_text_objects to include fully literal rawtext objects.
        An explicit Bedrock locale also includes rawtext resolved in full from
        this connection's resource packs. Supply translations instead of locale
        to match supported text resolved by an explicit TextTranslations instance.
        """
        return await self._require_chat().wait_for_content(
            *matchers, timeout=timeout, include_text_objects=include_text_objects, locale=locale, translations=translations,
        )

    def subscribe_text(
        self, callback: Callable[[TextEvent], None], *, kind: TextPacketType | None = None,
        author: str | None = None,
    ) -> Callable[[], None]:
        """Run a synchronous callback for matching text and return an idempotent unsubscribe."""
        return self._require_chat().subscribe_text(callback, kind=kind, author=author)

    def add_chat_pattern(self, name: str, pattern: ChatPatterns, *, repeat: bool = True) -> int:
        """Register a regex or a nonempty, ordered sequence of regexes and return its ID.

        Each server-relayed player chat message can advance a pattern by one step.
        Each regex searches the message text. Intervening messages are skipped.
        After completion the pattern starts over, or is removed if repeat is false.
        """
        return self._require_chat().add_pattern(name, pattern, repeat=repeat)

    def remove_chat_pattern(self, name_or_id: str | int) -> int:
        """Remove all patterns with the given name or one by ID and return the count."""
        return self._require_chat().remove_pattern(name_or_id)

    async def wait_for_chat_match(self, name_or_id: str | int, *, timeout: float = 15) -> ChatMatch:
        """Wait for the next completion by registered name or ID and return its captures.

        If several registrations of the same name complete together, the earliest
        registration wins. An unknown selector at the start raises KeyError.
        Registrations and partial progress survive a wait's timeout or cancellation.
        """
        return await self._require_chat().wait_for_match(name_or_id, timeout=timeout)

    def add_display_pattern(
        self, name: str, pattern: ChatPatterns, *, repeat: bool = True, locale: str | None = None,
        translations: TextTranslations | None = None,
    ) -> int:
        """Register an ordered pattern over incoming display text.

        Chat uses the same <author> message format as wait_for_message.
        By default, text objects must be entirely literal. An explicit Bedrock
        locale also includes rawtext resolved in full from this connection's packs.
        Supply translations instead of locale to use an explicit TextTranslations.
        """
        return self._require_chat().add_display_pattern(name, pattern, repeat=repeat, locale=locale, translations=translations)

    def remove_display_pattern(self, name_or_id: str | int) -> int:
        """Remove display patterns by name or ID and return the number removed."""
        return self._require_chat().remove_display_pattern(name_or_id)

    async def wait_for_display_match(self, name_or_id: str | int, *, timeout: float = 15) -> DisplayMatch:
        """Wait for the next matching display pattern and return its events and captures."""
        return await self._require_chat().wait_for_display_match(name_or_id, timeout=timeout)

    def subscribe_display_match(
        self, name_or_id: str | int, callback: Callable[[DisplayMatch], None],
    ) -> Callable[[], None]:
        """Run a synchronous callback for display pattern completions in this session.

        Select a registered pattern by ID or all registered patterns of a given
        name. The returned unsubscribe function can be called more than once.
        """
        return self._require_chat().subscribe_display_match(name_or_id, callback)

    def subscribe_chat_match(
        self, name_or_id: str | int, callback: Callable[[ChatMatch], None],
    ) -> Callable[[], None]:
        """Run a synchronous callback for pattern completions and return an idempotent unsubscribe."""
        return self._require_chat().subscribe_match(name_or_id, callback)

    def _require_chat(self) -> IncomingChat:
        if self._chat is not None:
            return self._chat
        session = self._session
        if self._chat_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("incoming chat is disabled")
        raise RuntimeError("player has not joined")

    async def wait_for_title(self, *, kind: TitleKind | None = None, timeout: float = 15) -> TitleEvent:
        """Wait for the next matching title packet dispatched after this wait starts.

        Raise TimeoutError if no match arrives by the deadline and ConnectionError
        if the stream closes before a match.
        """
        return await self._require_titles().wait_for_event(kind=kind, timeout=timeout)

    def subscribe_titles(
        self, callback: Callable[[TitleEvent], None], *, kind: TitleKind | None = None,
    ) -> Callable[[], None]:
        """Run a synchronous callback for matching titles and return an idempotent unsubscribe."""
        return self._require_titles().subscribe(callback, kind=kind)

    def _require_titles(self) -> TitlesHandler:
        if self._titles is not None:
            return self._titles
        session = self._session
        if self._titles_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("titles are disabled")
        raise RuntimeError("player has not joined")

    @property
    def command_catalog(self) -> CommandCatalog | None:
        """Return the latest immutable command advertisement, if available."""
        commands = self._commands
        return None if commands is None else commands.command_catalog

    @property
    def commands_enabled(self) -> bool | None:
        """Return the server's command-enabled flag for this session, if known."""
        commands = self._commands
        return None if commands is None else commands.commands_enabled

    def complete_command_name(self, prefix: str) -> tuple[str, ...] | None:
        """Complete the first command word from the current advertisement."""
        commands = self._commands
        return None if commands is None else commands.complete_name(prefix)

    def complete_command(self, text: str) -> tuple[str, ...] | None:
        """Suggest advertised command names, enum tokens, and literal tell targets.

        Return None when no catalog is available. This method sends no packets.
        """
        completion = self.complete_command_with_span(text)
        return None if completion is None else completion.tokens

    def complete_command_with_span(self, text: str) -> CommandCompletion | None:
        """Return completion tokens and their replacement span at the end of text.

        Start and end are Python string indices. Return None when no catalog is
        available, or an empty tokens tuple when no candidate matches.
        This method sends no packets.
        """
        commands = self._commands
        if commands is None:
            return None
        players = () if self._entities is None else self._entities.player_list()
        return commands.complete_command_with_span(text, (player.name for player in players))

    async def send_command(self, command: str) -> None:
        """Submit a player command, accepting an optional leading slash."""
        if self._commands is None:
            raise RuntimeError("player has not joined")
        await self._commands.send(command)

    async def execute_command(self, command: str, *, timeout: float = 15):
        """Submit a player command and observe the next command-style server text.

        The text has no request ID and does not prove the command took effect.
        """
        if self._commands is None:
            raise RuntimeError("player has not joined")
        return await self._commands.execute(command, timeout=timeout)

    async def execute_command_output(self, command: str, *, timeout: float = 15) -> CommandOutputPacket | v898.CommandOutputPacket:
        """Submit a player command and wait for matching native output on protocol 2225.

        A leading slash is optional. The server must send a CommandOutputPacket
        with the request UUID and PLAYER origin. Text-only feedback does not
        satisfy this wait. Replies with a success count of zero are returned.
        The timeout covers submission and receipt. The server may have executed
        the command before a timeout; this method does not resend it.
        """
        if self.protocol.number != 2225:
            raise NotImplementedError("typed command output is supported on protocol 2225")
        if self._commands is None:
            raise ConnectionError("player is not connected")
        return await self._commands.execute_output(command, timeout=timeout)

    async def set_command_block(
        self, position: tuple[int, int, int], command: str, *, timeout: float = 15,
        mode: Literal["impulse", "repeating", "chain"] | None = None, always_active: bool | None = None,
        conditional: bool | None = None, track_output: bool | None = None,
    ) -> BlockEntityUpdate:
        """Set the command text and selected settings of an observed command block on protocol 2225.

        A setting of None preserves its observed value. Send one edit and return
        the next matching direct block entity update within the deadline. The server
        decides whether to accept the edit. The update reports the observed edit,
        without proving command execution.
        """
        if self.protocol.number != 2225:
            raise NotImplementedError("command block editing is supported on protocol 2225")
        commands, blocks = self._commands, self._blocks
        if commands is None or blocks is None:
            raise ConnectionError("player is not connected")
        return await commands.set_command_block(
            blocks, position, command, timeout=timeout, mode=mode, always_active=always_active,
            conditional=conditional, track_output=track_output,
        )

    @property
    def health(self) -> float | None:
        """Latest server-reported health; None until a health packet arrives."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.health

    async def wait_for_health_update(self, timeout: float = 15) -> float:
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_health_update(timeout)

    @property
    def hunger(self) -> float | None:
        """Latest server-reported food level, or None until observed."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.hunger

    @property
    def experience_level(self) -> int | None:
        """Latest server-reported local-player experience level."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.experience_level

    @property
    def vitals(self) -> PlayerVitals:
        """Return server-reported health, food, air and experience bar values."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.vitals()

    @property
    def experience_balance(self) -> ExperienceBalance | None:
        """Derive the current protocol 2225 experience balance from observed vitals."""
        player_state, state = self._player_state, self._session_end_state
        if (self.protocol.number != 2225 or player_state is None or (state is not None and state.result is not None)
                or player_state.packets._reader_end_result()[0]):
            return None
        return _experience_balance(player_state.vitals())

    def subscribe_experience(self, callback: Callable[[PlayerVitals], None]) -> Callable[[], None]:
        """Observe each future local experience attributes packet in the joined session.

        The synchronous callback receives vitals after the entire packet is
        applied, including repeated reports. The returned function unsubscribes.
        """
        player_state = self._player_state
        state = self._get_session_end_state()
        if player_state is None or state is None:
            raise RuntimeError("player has not joined")
        if state.result is not None:
            raise ConnectionError("experience subscription stream is closed")
        return player_state.subscribe_experience(callback)

    async def wait_for_vitals_update(self, *, timeout: float = 15) -> PlayerVitals:
        """Wait for the next change in local-player vitals."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_vitals_update(timeout)

    @property
    def abilities(self) -> PlayerAbilities:
        """Latest ability snapshot reported by the server for this player."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.abilities

    async def wait_for_abilities(self, *, timeout: float = 15) -> PlayerAbilities:
        """Wait for the next server ability packet addressed to this player."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_abilities(timeout)

    @property
    def estimated_glide_boost_ticks_remaining(self) -> int | None:
        """Estimate the latest local glide boost in executed client ticks (protocol 2225)."""
        state = self._player_state
        return None if state is None else state.estimated_glide_boost_ticks_remaining

    async def wait_for_glide_boost(self, *, timeout: float | None = 15) -> GlideBoostEvent:
        """Wait for the next glide boost reported by the server for this player."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_glide_boost(timeout)

    def subscribe_attached_fireworks(self, callback: Callable[[EntityState], None]) -> Callable[[], None]:
        """Observe future sightings of fireworks attached to this player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_attached_fireworks(callback)

    async def wait_for_attached_firework(self, *, timeout: float | None = 15) -> EntityState:
        """Wait for the next visible firework sighting attached to this player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_attached_firework(timeout=timeout)

    @property
    def status_effects(self) -> tuple[PlayerEffect, ...]:
        """Return the observed active effects and their last announced durations."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.status_effects()

    async def wait_for_status_effects_update(self, *, timeout: float = 15) -> tuple[PlayerEffect, ...]:
        """Wait for the next change in local-player status effects."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_status_effects_update(timeout)

    async def wait_for_hunger_update(self, timeout: float = 15) -> float:
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_hunger_update(timeout)

    def subscribe_spawns(self, callback: Callable[[Literal["initial", "respawn"]], None]) -> Callable[[], None]:
        """Observe future local spawns synchronously, including across joins on this Bot.

        Register before joining to receive "initial" after the session is ready.
        "respawn" follows the server's first spawn-alive event after a local death.
        The returned function removes this individual registration.
        """
        observers = self._spawn_observers
        token = object()
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)

        return unsubscribe

    def _publish_spawn(self, kind: Literal["initial", "respawn"]) -> None:
        for callback in tuple(self._spawn_observers.values()):
            try:
                callback(kind)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "spawn observer failed", "exception": error, "callback": callback,
                })

    async def respawn(self, *, timeout: float = 15) -> tuple[float, float, float]:
        """Request respawn and acknowledge the server-provided spawn position."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.respawn(timeout=timeout)

    @property
    def is_dead(self) -> bool:
        """Whether the server has reported zero or lower health for this player."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return self._player_state.is_dead

    async def wait_for_death(self, *, timeout: float = 15) -> DeathEvent:
        """Wait for the next death message sent directly to this player."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_death(timeout)

    async def wait_for_respawn(self, *, timeout: float = 15) -> tuple[float, float, float]:
        """Wait for the next server-reported respawn position after a death."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        return await self._player_state.wait_for_respawn(timeout)

    async def submit_respawn(self, *, timeout: float = 15) -> None:
        """Submit the Respawn input and leave acknowledgment to the session."""
        if self._player_state is None:
            raise RuntimeError("player has not joined")
        await self._player_state.submit_respawn(timeout=timeout)

    @property
    def observed_players(self) -> tuple[PlayerListEntry, ...]:
        """Snapshot this session's server player list, including entries beyond entity visibility."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.player_list()

    def observed_player_equipment(self, runtime_id: int) -> PlayerEquipmentSnapshot | None:
        """Read the latest equipment snapshot for a visible remote player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.player_equipment(runtime_id)

    async def wait_for_player_equipment_change(
        self, runtime_id: int, *, timeout: float | None = 15,
    ) -> PlayerEquipmentSnapshot:
        """Wait for the next equipment change on the current visible player instance."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_player_equipment_change(runtime_id, timeout=timeout)

    def subscribe_player_equipment_changes(
        self, callback: Callable[[PlayerEquipmentSnapshot], None], *, runtime_id: int,
    ) -> Callable[[], None]:
        """Observe changes to a visible remote player's equipment via a synchronous callback.

        Returns an idempotent unsubscribe function. The subscription ends when
        the current player instance leaves view, the dimension changes, or the session ends.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_player_equipment_changes(callback, runtime_id=runtime_id)

    def observed_actor_equipment(self, runtime_id: int) -> ActorEquipmentSnapshot | None:
        """Read the latest equipment snapshot for a tracked non-player actor, if reported."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.actor_equipment(runtime_id)

    async def wait_for_actor_equipment_change(
        self, runtime_id: int, *, timeout: float | None = 15,
    ) -> ActorEquipmentSnapshot:
        """Wait for the next equipment report that changes the current non-player actor's snapshot."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_actor_equipment_change(runtime_id, timeout=timeout)

    def subscribe_actor_equipment_changes(
        self, callback: Callable[[ActorEquipmentSnapshot], None], *, runtime_id: int,
    ) -> Callable[[], None]:
        """Observe future equipment changes via a synchronous callback.

        The subscription can start before the first report. It ends when this
        non-player instance leaves view or is replaced, the dimension changes,
        or the connection ends. Returns an idempotent unsubscribe function.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_actor_equipment_changes(callback, runtime_id=runtime_id)

    async def wait_for_player_list_update(
        self, *, action: Literal["add", "remove"] | None = None,
        player_uuid: UUID | None = None, timeout: float = 15,
    ) -> tuple[PlayerListChange, ...]:
        """Return matching entries from the next player-list packet dispatched after the wait starts."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_player_list_update(
            action=action, player_uuid=player_uuid, timeout=timeout,
        )

    def subscribe_player_list_updates(
        self, callback: Callable[[tuple[PlayerListChange, ...]], None], *,
        action: Literal["add", "remove"] | None = None, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Call back with matching changes in packet order after each live roster update.

        Returns an idempotent unsubscribe function for the synchronous callback.
        The subscription ends with the current session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_player_list_updates(callback, action=action, player_uuid=player_uuid)

    def subscribe_player_membership(
        self, callback: Callable[[PlayerMembershipEvent], None], *, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Observe future joins and departures on the server's player list.

        The synchronous callback receives the joined or last departed member
        snapshot after the entry and its visible actor associations are applied.
        The optional UUID filter also matches future rejoins. Returns an
        idempotent unsubscribe function. The subscription ends with the session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_player_membership(callback, player_uuid=player_uuid)

    async def wait_for_player_skin_update(
        self, player_uuid: UUID, *, timeout: float | None = 15,
    ) -> PlayerSkinSnapshot | None:
        """Return the skin from the next live update applied to this listed UUID."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_player_skin_update(player_uuid, timeout=timeout)

    def subscribe_player_skin_updates(
        self, callback: Callable[[PlayerListEntry], None], *, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Call back with the updated roster entry after each live skin packet for a listed UUID.

        Returns an idempotent unsubscribe function for the synchronous callback.
        The subscription ends with the current session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_player_skin_updates(callback, player_uuid=player_uuid)

    def subscribe_player_changes(
        self, callback: Callable[[PlayerListEntry], None], *, uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Observe changed snapshots for members already on this session's roster.

        The synchronous callback receives the applied member snapshot in wire
        order. Initial adds, removals, and unchanged entries emit no snapshots.
        An optional UUID filter also matches future reentries. The returned
        unsubscribe function is idempotent and the subscription ends with
        the session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_player_changes(callback, player_uuid=uuid)

    @property
    def observed_entities(self) -> tuple[EntityState, ...]:
        """Server-observed actors, including other players; not a complete world scan."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.snapshot()

    def observed_entity_metadata(self, runtime_id: int) -> Mapping[int, EntityMetadataValue] | None:
        """Return the current remote actor's immutable metadata, or None if it is unconfirmed."""
        return None if self._entities is None else self._entities.observed_entity_metadata(runtime_id)

    def observed_entity_geometry(self, runtime_id: int) -> EntityGeometry | None:
        """Read a current remote entity's pose, reported dimensions, feet and supported box without sending packets."""
        if self._entities is None or self._blocks is None:
            return None
        return self._entities.observed_entity_geometry(runtime_id, self._blocks)

    def observed_navigation_target(self, runtime_id: int) -> NavigationTarget | None:
        """Read a remote player or ordinary villager with verified navigation feet without sending packets."""
        return None if self._entities is None else self._entities.observed_navigation_target(runtime_id)

    def subscribe_entity_metadata_updates(
        self, callback: Callable[[EntityMetadataUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Call back once per live SetActorData report after applying the packet.

        A runtime filter binds the current remote actor instance. Unfiltered
        subscriptions continue across dimensions. The returned function is
        idempotent and the subscription ends with the session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_metadata_updates(callback, runtime_id=runtime_id)

    def subscribe_entity_lifecycle(self, callback: Callable[[EntityLifecycleEvent], None]) -> Callable[[], None]:
        """Observe future entries and departures of visible remote actors in this session.

        The callback runs synchronously after the packet updates the cache and
        receives an immutable snapshot. The returned unsubscribe function is
        idempotent. The subscription continues across dimension changes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_lifecycle(callback)

    def subscribe_entity_glides(self, callback: Callable[[EntityState], None]) -> Callable[[], None]:
        """Observe glide starts by visible remote players during this session.

        Each callback receives the immutable snapshot at a server-reported change
        from non-gliding to gliding. The first known flag for each visible instance
        establishes its initial state. The returned function unsubscribes and can
        be called repeatedly.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_glides(callback)

    def subscribe_entity_crouch_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe changes to the reported sneaking flag of visible remote players.

        Callbacks receive the immutable snapshot after each change between known
        flag values. A runtime filter binds the current player instance. The
        returned function unsubscribes and can be called repeatedly.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_crouch_changes(callback, runtime_id=runtime_id)

    async def wait_for_entity_crouch_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next change between known sneaking flag values.

        The result is the updated snapshot. A runtime filter binds the current
        remote player instance. Use ``timeout=None`` to wait without a deadline.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_crouch_change(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_sleep_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe changes between known sleeping flag values for visible remote players.

        The callback receives the updated immutable snapshot. A runtime filter
        binds the current player instance. The returned unsubscribe function is
        idempotent.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_sleep_changes(callback, runtime_id=runtime_id)

    async def wait_for_entity_sleep_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next change between known sleeping flag values.

        The result is the updated snapshot. A runtime filter binds the current
        remote player instance. Use ``timeout=None`` to wait without a deadline.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_sleep_change(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_item_use_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe reported item-use starts and stops for visible remote players.

        The synchronous callback receives the updated immutable snapshot on
        changes between known values. A runtime filter binds the current
        player instance. The returned unsubscribe function is idempotent.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_item_use_changes(callback, runtime_id=runtime_id)

    async def wait_for_entity_item_use_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next reported start or stop of a remote player's item use.

        The result is the updated snapshot. A runtime filter binds the current
        player instance. Use ``timeout=None`` to wait without a deadline.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_item_use_change(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_name_tag_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe live name tag reports that change a visible remote entity's snapshot.

        The callback receives the updated immutable snapshot. A runtime filter
        binds the current entity instance. The returned unsubscribe is idempotent.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_name_tag_changes(callback, runtime_id=runtime_id)

    async def wait_for_entity_name_tag_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next live name tag report that changes the snapshot."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_name_tag_change(runtime_id=runtime_id, timeout=timeout)

    def entity_at_cursor(self, *, max_distance: float = 3.5,
                         source: Literal["head", "input"] = "head") -> EntityCursorResult:
        """Read the first supported target on the ordinary player's current view ray.

        The default head source requires an observed grounded head pose.
        Explicit input traces the current ordinary client input eye, not an
        assertion that the two references or official client selection agree.
        Eligibility uses the nominal box and the integer part of the finite,
        nonnegative range. The returned distance is to the expanded box.
        Equal entity distances use ascending runtime ID. For ordinary 2259
        vanilla living actors without a verified selection box, a current
        raw pose and reported dimensions may bound uncertainty locally using
        a conservative estimate, never a selectable hitbox. Unresolved
        overlapping geometry, unbounded uncertainty, or coincident block
        entries yield unknown. This query sends no packets.
        """
        entities, movement, blocks = self._entities, self._movement, self._blocks
        if entities is None or movement is None or blocks is None:
            raise RuntimeError("player has not joined")
        if source == "head":
            pose = movement._entity_cursor_pose()
        elif source == "input":
            pose = movement._entity_input_cursor_pose()
        else:
            raise ValueError("source must be 'head' or 'input'")
        if self._player_state is not None and self._player_state.abilities.flying is True:
            pose = None
        return entities.entity_at_cursor(pose, blocks, max_distance)

    def nearest_player(self, match: Callable[[EntityState], bool] | None = None) -> EntityState | None:
        """Return the nearest observed remote player matching an optional predicate.

        Return None when the local feet position is unknown or there is no match.
        """
        if self._entities is None or self._movement is None:
            raise RuntimeError("player has not joined")
        return self._entities.nearest_player(self._movement.observed_feet_position, match)

    def nearest_entity(self, match: Callable[[EntityState], bool] | None = None) -> EntityState | None:
        """Return the nearest observed entity in the current dimension, excluding yourself.

        Compare three-dimensional distance using observed player feet and the
        observed position of other entities. A tie uses the smaller unique ID.
        An optional synchronous predicate receives each eligible snapshot.
        Return None if the local feet position is unknown or there is no match.
        This query sends no packets.
        """
        if self._entities is None or self._movement is None:
            return None
        return self._entities.nearest_entity(self._movement.observed_feet_position, match)

    @property
    def observed_drops(self) -> tuple[EntityState, ...]:
        """Dropped items visible on this player stream, not all world drops."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.drops()

    async def attack_entity(self, runtime_id: int, *, hit_height: float = 0.5) -> None:
        """Submit a held-item attack; server damage or removal must be observed separately."""
        self._require_inventory_enabled()
        if self._entities is None or self._movement is None or self._inventory is None:
            raise RuntimeError("player has not joined")
        await self._entities.attack(self._movement, self._inventory, runtime_id,
                                    hit_height=hit_height)

    async def swing(self, source: str = "NONE", *, hand: Literal["mainhand", "offhand"] = "mainhand") -> None:
        """Submit a swing animation for the selected hand, then return None.

        Offhand requires a protocol with an animation hand slot. Server
        acceptance and broadcasting are separate observations.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        await self._entities.swing(self.player_id, source, hand=hand)

    async def animate(self, action_name: str, data: float = 0.0) -> None:
        """Submit a protocol-supported animation for this player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        await self._entities.animate(self.player_id, action_name, data)

    async def missed_swing(self) -> int:
        """Left-click air; return the submitted input tick, not BDS acceptance."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._movement.missed_swing()

    async def emote(self, piece_id: str, mute_chat: bool = False) -> None:
        """Submit this player's emote and its requested chat preference."""
        session = self._session
        if session is None or session.player_id is None:
            raise RuntimeError("player has not joined")
        identity = session.identity
        xuid = identity._xuid if isinstance(identity, _OnlineIdentity) else ""
        binding = self.protocol.binding
        await session.packets.send(binding.EmotePacket(
            runtime_id=session.player_id, piece_id=piece_id, emote_ticks=0,
            xuid=xuid, platform_id="", flags=int(binding.EmotePacket.Flags.MUTE_EMOTE_CHAT) if mute_chat else 0,
        ))

    async def change_skin(self, skin_id: str | Skin, rgba: Sequence[int] | None = None) -> None:
        """Submit a classic Skin or a string ID with an optional solid RGBA color."""
        session = self._session
        if session is None or session.player_uuid is None:
            raise RuntimeError("player has not joined")
        await session.packets.send(skin_packet(self.protocol.binding, session.player_uuid, skin_id, rgba))

    async def interact_entity(self, runtime_id: int, *, hit_height: float = 0.5) -> None:
        """Submit a right-click on an actor; observe server events to confirm its effect."""
        self._require_inventory_enabled()
        if self._entities is None or self._movement is None or self._inventory is None:
            raise RuntimeError("player has not joined")
        await self._entities.interact(self._movement, self._inventory, runtime_id,
                                      hit_height=hit_height)

    async def interact_entity_at(self, runtime_id: int, position: tuple[float, float, float]) -> None:
        """Submit one main-hand interaction on a visible actor at a finite world point.

        Raises LookupError if the target is unknown or its instance changes before
        submission. The action leaves aim unchanged and returns after submission.
        """
        self._require_inventory_enabled()
        if self._entities is None or self._movement is None or self._inventory is None:
            raise RuntimeError("player has not joined")
        await self._entities.interact_at(self._movement, self._inventory, runtime_id, position)

    @property
    def vehicle(self) -> VehicleLink | None:
        """The local player's current ride link as reported by the server."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.vehicle()

    @property
    def vehicle_links(self) -> tuple[VehicleLink, ...]:
        """Independent snapshots of all ride links observed by this player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.vehicle_links()

    def subscribe_vehicle_links(
        self, callback: Callable[[VehicleLinkChange], None], *,
        rider_entity_id: int | None = None, vehicle_entity_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future ride transitions and return an unsubscribe function.

        Filters use server unique IDs. A vehicle filter matches either side of
        a transition. Link packets have reason `link`; cache invalidations
        have reason `unobserved`. One synchronous callback runs per change.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_vehicle_links(
            callback, rider_entity_id=rider_entity_id, vehicle_entity_id=vehicle_entity_id,
        )

    async def mount(self, runtime_id: int) -> None:
        """Submit a right-click on an observed vehicle; watch its link to confirm seating."""
        self._require_inventory_enabled()
        if self._entities is None or self._movement is None or self._inventory is None:
            raise RuntimeError("player has not joined")
        await self._entities.mount(self._movement, self._inventory, runtime_id)

    async def dismount(self) -> None:
        """Submit a dismount from the known vehicle; observe `vehicle` for the result."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        await self._entities.dismount()

    async def set_boat_input(self, *, forward: bool = False, turn: Literal["left", "right"] | None = None) -> None:
        """Hold paddle controls on the scheduled input frames for an observed boat driver.

        The default releases both inputs without clearing the observed seat. A seat
        or dimension change discards held controls. Ground input resumes from a
        current server-observed player position. Return after setting input for
        subsequent frames. Observe boat motion separately to confirm the effect.
        """
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.set_boat_input(forward=forward, turn=turn)

    async def set_horse_input(
        self, direction: Literal["forward", "backward"] | None = None, *,
        strafe: Literal["left", "right"] | None = None,
    ) -> None:
        """Hold full-strength riding input for an observed horse, donkey, or mule on protocol 2225.

        The local player must occupy the driver's seat of a tamed, saddled
        adult mount. Both axes are relative to the current view, which the call
        leaves in place. Each call replaces both axes. Omit both to release
        them while still mounted. Losing the seat or saddle discards both.
        The call sets future input. Observe the horse to confirm its motion.
        """
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.set_horse_input(direction, strafe=strafe)

    @property
    def trade_offers(self) -> TradeOffers | None:
        """Return the current trade window's latest server quote, or None if unavailable."""
        self._require_inventory_enabled()
        trading = self._trading
        return None if trading is None else trading.current_offers

    async def open_trade(self, runtime_id: int, *, timeout: float = 15) -> TradeOffers:
        """Interact with an observed actor and return its server-issued trade offers."""
        self._require_inventory_enabled()
        if self._trading is None:
            raise RuntimeError("player has not joined")
        return await self._trading.open(runtime_id, timeout=timeout)

    async def execute_trade(self, recipe_net_id: int, destination_slot: int, *, timeout: float = 15):
        """Submit a quoted villager exchange and await the matching server response."""
        self._require_inventory_enabled()
        if self._trading is None:
            raise RuntimeError("player has not joined")
        return await self._trading.exchange(recipe_net_id, destination_slot, timeout=timeout)

    async def trade_many(self, recipe_net_id: int, count: int, *, timeout: float = 15) -> TradeManyResult:
        """Attempt up to count exchanges for the current quote in the open trade window.

        The operation stays in that window. The result counts confirmed trades
        and records partial staging. An interruption can attach known progress
        to the original exception as trade_progress.
        """
        self._require_inventory_enabled()
        if self._trading is None:
            raise RuntimeError("player has not joined")
        return await self._trading.trade_many(recipe_net_id, count, timeout=timeout)

    async def stage_trade_ingredient(
        self, source_slot: int, amount: int, *, ingredient: int = 1,
        timeout: float = 15,
    ):
        """Place an inventory stack into an open trade input; await BDS's response."""
        self._require_inventory_enabled()
        if self._trading is None:
            raise RuntimeError("player has not joined")
        return await self._trading.stage_ingredient(
            source_slot, amount, ingredient=ingredient, timeout=timeout
        )

    async def unstage_trade_ingredient(
        self, destination_slot: int, *, ingredient: int = 1, timeout: float = 15
    ):
        """Return a staged trade input to inventory; await the BDS stack response."""
        self._require_inventory_enabled()
        if self._trading is None:
            raise RuntimeError("player has not joined")
        return await self._trading.unstage_ingredient(
            destination_slot, ingredient=ingredient, timeout=timeout
        )

    async def collect_drop(
        self, runtime_id: int, *, ticks: int = 120, timeout: float = 15
    ) -> EntityState:
        """Approach the observed drop and confirm the matching own pickup.

        When the follow's input release has already started, allow it to finish
        within timeout. If the operation fails after a matching Take, the
        exception retains that observed ItemPickup as pickup_receipt.
        """
        if self._entities is None or self._movement is None:
            raise RuntimeError("player has not joined")
        return await self._entities.collect_drop(
            self._movement, runtime_id, self.player_id, ticks=ticks, timeout=timeout, blocks=self._blocks,
        )

    async def wait_for_item_drop(self, timeout: float = 15) -> EntityState:
        """Observe the next item actor spawn sent by the server."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_item_drop(timeout)

    async def wait_for_item_pickup(
        self, *, item_runtime_id: int | None = None, collector_runtime_id: int | None = None,
        item_entity_id: int | None = None, collector_entity_id: int | None = None, timeout: float = 15,
    ) -> ItemPickup:
        """Wait for the next server-reported item pickup matching the supplied IDs."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_item_pickup(
            item_runtime_id=item_runtime_id, collector_runtime_id=collector_runtime_id,
            item_entity_id=item_entity_id, collector_entity_id=collector_entity_id, timeout=timeout,
        )

    async def wait_for_entity_spawn(
        self, *, actor_type: str | None = None, timeout: float = 15
    ) -> EntitySpawn:
        """Wait for the next matching AddActorPacket.

        Passing actor_type="minecraft:painting" also accepts AddPaintingPacket (22).
        Visible paintings are available through observed_entities independently of this wait.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_spawn(actor_type=actor_type, timeout=timeout)

    async def wait_for_entity_removal(self, entity_id: int, *, timeout: float = 15) -> None:
        """Observe the server removing the actor with this unique ID from view."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        await self._entities.wait_for_removal(entity_id, timeout=timeout)

    async def wait_for_entity_swing(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntitySwing:
        """Wait for the next server swing in the current dimension.

        A runtime filter binds the current entity instance or the local player.
        An unfiltered wait can return a swing without an observed entity.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_swing(runtime_id=runtime_id, timeout=timeout)

    def subscribe_shield_blocks(
        self, callback: Callable[[ShieldBlockEvent], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe server-reported shield blocks by the local player or a tracked remote player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_shield_blocks(callback, runtime_id=runtime_id)

    async def wait_for_shield_block(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> ShieldBlockEvent:
        """Wait for the next shield block by the local player or a tracked remote player."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_shield_block(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_swings(
        self, callback: Callable[[EntitySwing], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received swings and return an idempotent unsubscribe function.

        A runtime-filtered subscription ends when its instance leaves view or the
        dimension changes. Unfiltered subscriptions continue for the session.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_swings(callback, runtime_id=runtime_id)

    async def wait_for_entity_critical_effect(
        self, *, kind: EntityCriticalEffectKind | None = None, runtime_id: int | None = None,
        timeout: float | None = 15,
    ) -> EntityCriticalEffect:
        """Wait for the next matching server critical-hit visual in the current dimension.

        A runtime filter binds the current entity instance or the local player.
        Without that filter, the visual can refer to an unobserved actor.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_critical_effect(kind=kind, runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_critical_effects(
        self, callback: Callable[[EntityCriticalEffect], None], *,
        kind: EntityCriticalEffectKind | None = None, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Deliver critical-hit visuals to a synchronous callback and return an idempotent unsubscribe function.

        A runtime-filtered subscription ends when the actor leaves view, its
        identity changes, or the dimension changes. Other subscriptions last
        until the session ends or they are unsubscribed.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_critical_effects(callback, kind=kind, runtime_id=runtime_id)

    async def wait_for_entity_health_event(
        self, *, kind: EntityHealthEventKind | None = None, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityHealthEvent:
        """Wait for the next received hurt or death of a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_health_event(kind=kind, runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_health_events(
        self, callback: Callable[[EntityHealthEvent], None], *,
        kind: EntityHealthEventKind | None = None, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received hurt and death events and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_health_events(callback, kind=kind, runtime_id=runtime_id)

    async def wait_for_entity_actor_event(
        self, *, runtime_id: int | None = None, event_id: int | None = None, timeout: float | None = 15,
    ) -> EntityActorEvent:
        """Wait for the next matching actor event from a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_actor_event(runtime_id=runtime_id, event_id=event_id, timeout=timeout)

    def subscribe_entity_actor_events(
        self, callback: Callable[[EntityActorEvent], None], *, runtime_id: int | None = None,
        event_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe matching actor events and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_actor_events(callback, runtime_id=runtime_id, event_id=event_id)

    async def wait_for_entity_attribute_update(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityAttributeUpdate:
        """Wait for the next attribute packet applied to a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_attribute_update(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_attribute_updates(
        self, callback: Callable[[EntityAttributeUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received attribute updates and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_attribute_updates(callback, runtime_id=runtime_id)

    async def wait_for_entity_effect_update(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityEffectUpdate:
        """Wait for the next effect packet applied to a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_effect_update(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_effect_updates(
        self, callback: Callable[[EntityEffectUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received effect updates and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_effect_updates(callback, runtime_id=runtime_id)

    def subscribe_entity_visible_effect_changes(
        self, callback: Callable[[EntityVisibleEffectUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future visual-effect metadata changes for tracked remote entities."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_visible_effect_changes(callback, runtime_id=runtime_id)

    async def wait_for_entity_visible_effect_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityVisibleEffectUpdate:
        """Wait for the next matching visual-effect metadata change."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_entity_visible_effect_change(runtime_id=runtime_id, timeout=timeout)

    def subscribe_entity_movement(self, callback: Callable[[EntityMovementUpdate], None]) -> Callable[[], None]:
        """Observe future movement packets for visible remote entities during this session.

        The synchronous callback receives an immutable update after the cache is
        updated. The returned unsubscribe function is idempotent. Subscriptions
        continue across dimension changes and entity replacement.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return self._entities.subscribe_entity_movement(callback)

    async def wait_for_entity_movement(
        self, runtime_id: int, *, timeout: float = 15
    ) -> EntityMovement:
        """Observe one actor movement event, not a continuously tracked position."""
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_movement(runtime_id, timeout=timeout)

    async def wait_for_entity_movement_matching(
        self, runtime_id: int, predicate: Callable[[EntityState], bool], *,
        entity_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Return the first snapshot of a visible entity that matches the synchronous predicate.

        The current snapshot is checked first, followed by each server movement
        update in packet order. Pass the entity's unique ID to verify the runtime
        ID binding. The wait ends when the entity leaves view or is replaced,
        the dimension changes, or the session ends.
        """
        if self._entities is None:
            raise RuntimeError("player has not joined")
        return await self._entities.wait_for_movement_matching(
            runtime_id, predicate, entity_id=entity_id, timeout=timeout,
        )

    async def wait_for_server_disconnect(self, timeout: float = 15):
        if self._session is None:
            raise RuntimeError("player has not joined")
        return await self._session.wait_for_server_disconnect(timeout)

    def subscribe_error(self, callback: Callable[[RecoverableError], None]) -> Callable[[], None]:
        """Observe future recoverable inbound parse errors synchronously.

        Register before or after joining. The subscription follows this Bot across joins.
        The returned function unsubscribes. Use subscribe_session_end for reader termination.
        """
        token = object()
        self._error_observers[token] = callback
        owner_ref = ref(self)

        def unsubscribe() -> None:
            owner = owner_ref()
            if owner is not None:
                owner._error_observers.pop(token, None)

        return unsubscribe

    def _publish_error(self, session: JoinSession, diagnostic: RecoverableError) -> None:
        if self._session is not session or session._end_state.result is not None:
            return
        observers = self._error_observers
        for token, callback in tuple(observers.items()):
            if token not in observers:
                continue
            try:
                callback(diagnostic)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "error observer failed", "exception": error, "callback": callback,
                })

    def subscribe_session_end(self, callback: Callable[[SessionEnd], None]) -> Callable[[], None]:
        """Call back synchronously with the first end of each joined session.

        Register before or after joining. The subscription persists across
        joins and only observes future ends. The returned function unsubscribes.
        """
        observers = self._session_end_observers
        token = object()
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)

        return unsubscribe

    def _publish_session_end(self, result: SessionEnd) -> None:
        if self._session is not None:
            end_input_observation = getattr(self._session.packets, "_end_input_observation", None)
            if callable(end_input_observation):
                end_input_observation()
        if self._movement is not None and result.kind != "local_close":
            cause = None
            if self._session is not None:
                _, cause = self._session.packets._reader_end_result()
            self._movement._end_session(cause)
        if self._terrain_writer is not None:
            self._terrain_writer.stop(finished=result.kind == "local_close")
        self._placement_completion_observers.clear()
        self._entity_placement_completion_observers.clear()
        if self._player_state is not None:
            self._player_state._end_experience_observation()
        for callback in tuple(self._session_end_observers.values()):
            try:
                callback(result)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "session end observer failed", "exception": error, "callback": callback,
                })

    def _get_session_end_state(self) -> _SessionEndState | None:
        state = self._session_end_state
        session = self._session
        if state is not None and state.result is None and session is not None:
            session._sync_session_end()
        return state

    @property
    def session_end(self) -> SessionEnd | None:
        """Return the first observed end through teardown and until the next join attempt."""
        state = self._get_session_end_state()
        return None if state is None else state.result

    async def wait_for_session_end(self, timeout: float | None = 15) -> SessionEnd:
        """Wait for the last joined session's first end, or return its existing snapshot."""
        state = self._get_session_end_state()
        if state is None:
            raise RuntimeError("player has not joined")
        return await state.wait(timeout)

    async def wait_for_input_end(self) -> None:
        """Wait for the session's scheduled input to stop, or raise its send failure."""
        if self._movement is None:
            raise RuntimeError("player has not joined")
        await self._movement.wait_for_input_end()

    def _require_clock(self) -> ClientClock:
        attempt = self._attempt
        if attempt is None:
            raise RuntimeError("player has no active connection")
        return attempt.clock

    def get_tick(self) -> int:
        """Return the active connection's executed logical tick count, including during loading."""
        return self._require_clock().get_tick()

    async def wait_ticks(self, ticks: int) -> int:
        """Wait for the current connection to execute more logical ticks and return its tick count."""
        return await self._require_clock().wait_ticks(ticks)

    def subscribe_ticks(self, callback: Callable[[int], None]) -> Callable[[], None]:
        """Call back synchronously on future executed client ticks, including during loading.

        Each call receives the current count from get_tick(). The subscription ends
        when the connection's clock stops. The returned function unsubscribes sooner.
        Raise RuntimeError without an active connection.
        """
        return self._require_clock().subscribe_ticks(callback)

    def subscribe_teleport_acknowledgements(
        self, callback: Callable[[TeleportAcknowledgement], None],
    ) -> Callable[[], None]:
        """Observe future teleport acknowledgements submitted on the joined connection.

        The synchronous callback receives the encoded frame's client tick and
        position. The event describes local submission to the transport.
        The returned function unsubscribes. Subscriptions end with the session.
        """
        session = self._session
        if session is None or self._session_end_state is not session._end_state or self.session_end is not None:
            raise RuntimeError("player has not joined")
        return session.packets._subscribe_teleport_acknowledgements(callback)

    def subscribe_movement_inputs(
        self, callback: Callable[[SubmittedMovementInput], None],
    ) -> Callable[[], None]:
        """Observe successfully submitted PlayerAuthInput frames on the joined connection.

        The synchronous callback receives an immutable snapshot of the encoded
        input's tick, position, delta, flag names and (pitch, yaw) rotation in
        degrees when both axes are finite. The returned function unsubscribes,
        and subscriptions end with the session.
        Raise RuntimeError without an active joined connection.
        """
        session = self._session
        if session is None or self._session_end_state is not session._end_state or self.session_end is not None:
            raise RuntimeError("player has not joined")
        return session.packets._subscribe_movement_inputs(callback)

    def subscribe_predicted_landings(self, callback: Callable[[PredictedLanding], None]) -> Callable[[], None]:
        """Observe submitted local landings from ordinary stationary standing jumps.

        Match the immutable event's jump_tick to the tick returned by jump().
        A result requires known full support and observed space for the jump.
        The event describes local prediction. Server observations are available
        separately through movement_state.on_ground. The returned function
        unsubscribes, and subscriptions end with the joined session.
        """
        movement, session = self._movement, self._session
        if (movement is None or session is None or self._session_end_state is not session._end_state
                or self.session_end is not None):
            raise RuntimeError("player has not joined")
        return movement._subscribe_predicted_landings(callback)

    def _require_prediction_session(self) -> tuple[Movement, _SessionEndState]:
        session, movement = self._session, self._movement
        if (session is None or movement is None or self._session_end_state is not session._end_state
                or self.session_end is not None):
            raise RuntimeError("player has not joined")
        return movement, session._end_state

    def subscribe_prediction_steps(self, callback: Callable[[PredictionStep], None]) -> Callable[[], None]:
        """Observe future fully committed ordinary prediction steps of this session."""
        if not callable(callback) or any(iscoroutinefunction(target) or isasyncgenfunction(target)
                                         for target in (callback, getattr(type(callback), "__call__", None))):
            raise TypeError("callback must be synchronous")
        movement, _ = self._require_prediction_session()
        return movement._subscribe_prediction_steps(callback)

    async def wait_for_prediction_steps(self, count: int = 1, *, timeout: float | None = 15) -> PredictionStep | None:
        """Return the last of count future steps, or None immediately for a non-positive count."""
        if type(count) is not int:
            raise TypeError("count must be an integer")
        if count <= 0:
            return None
        movement, state = self._require_prediction_session()
        completed = asyncio.get_running_loop().create_future()

        def observe(step: PredictionStep) -> None:
            nonlocal count
            count -= 1
            if count == 0:
                completed.set_result(step)

        unsubscribe = movement._subscribe_prediction_steps(observe)
        ended = asyncio.create_task(state.wait(None))
        try:
            async with asyncio.timeout(timeout):
                await asyncio.wait((completed, ended), return_when=asyncio.FIRST_COMPLETED)
            if completed.done():
                return completed.result()
            raise ConnectionError("prediction session ended")
        finally:
            unsubscribe()
            completed.cancel()
            ended.cancel()
            await asyncio.gather(ended, return_exceptions=True)

    @property
    def packets(self):
        """Expose typed and raw packet I/O for external extensions.

        Observe player input here, but use Bot actions to send it.
        """
        session = self._session
        if session is None or (self._auto_protocol and self._session_end_state is not session._end_state):
            raise RuntimeError("player has not joined")
        return session.packets

    async def close(self, *, reason: str | None = None) -> None:
        """Close the connection, using reason if local close ends the session.

        Concurrent closes of the same connection share its cleanup.
        Cancelling a close waiter does not abandon connection teardown.
        """
        attempt = self._attempt
        supplied = self._closing_supplied if attempt is None else attempt.supplied
        callback = _current_supplied_callback(self)
        if callback is not None:
            if supplied is None or callback.transport() is not supplied:
                return
            if not callback.finished.is_set():
                if supplied.completion is None:
                    assert attempt is not None
                    self._begin_supplied_close(attempt, reason, callback)
                    if callback.kind == "credentials":
                        await _await_join_cleanup(supplied.start_close(), propagate_cancellation=True)
                return
        if supplied is not None:
            if attempt is not None:
                self._begin_supplied_close(attempt, reason)
            assert supplied.completion is not None
            await _await_join_cleanup(supplied.completion, propagate_cancellation=True)
            return
        if attempt is None:
            if self._closing_native is not None:
                await _await_join_cleanup(self._closing_native, propagate_cancellation=True)
            return
        shared = attempt.close_result
        if shared is None:
            shared = self._begin_native_close(attempt, reason)
        await _await_join_cleanup(shared, propagate_cancellation=True)

    def _begin_native_close(self, attempt: _ConnectionAttempt, reason: str | None) -> asyncio.Future[None]:
        shared = attempt.close_result = asyncio.get_running_loop().create_future()
        self._closing_native = shared
        complete = None
        if attempt.pending is not None:
            complete = attempt.close_complete = asyncio.Event()

        def finished():
            if complete is not None:
                complete.set()
            if self._closing_native is shared:
                self._closing_native = None

        # Publish the completion before synchronous detachment: an eager end
        # observer can start a duplicate close while this attempt is still current.
        try:
            drain = self._detach_session(attempt, reason)
        except BaseException as error:
            shared.set_exception(error)
            shared.exception()
            finished()
            if self._attempt is attempt:
                attempt.close_result = None
        else:
            attempt.close_task = self._start_close_drain(drain, shared, finished)
        return shared

    @staticmethod
    def _start_close_drain(drain, shared, finished):
        async def finish_close() -> None:
            try:
                await drain
            except BaseException as error:
                shared.set_exception(error)
                shared.exception()
            else:
                shared.set_result(None)
            finally:
                finished()

        return asyncio.create_task(finish_close())

    def _begin_supplied_close(self, attempt: _ConnectionAttempt, reason: str | None,
                              initiator: _SuppliedCallback | None = None) -> None:
        supplied = attempt.supplied
        assert supplied is not None
        if supplied.completion is not None:
            return
        shared = supplied.completion = asyncio.get_running_loop().create_future()

        def finished():
            if self._closing_supplied is supplied:
                self._closing_supplied = None

        drain = self._detach_session(attempt, reason, initiator=initiator)
        supplied.drain_task = self._start_close_drain(drain, shared, finished)

    def _detach_session(self, attempt: _ConnectionAttempt, reason: str | None, *,
                        initiator: _SuppliedCallback | None = None):
        supplied = attempt.supplied
        component_errors: list[BaseException] = []

        @contextmanager
        def cleanup_step(errors: list[BaseException]):
            try:
                yield
            except BaseException as error:
                errors.append(error)

        def close_component(component):
            if component is not None:
                with cleanup_step(component_errors):
                    component.close()

        session = attempt.session
        state = self._session_end_state
        if state is not None and state.result is None and session is not None:
            with cleanup_step(component_errors) if supplied is not None else nullcontext():
                session._on_local_close(reason)
        # A synchronous end observer can eagerly detach this attempt.
        if self._attempt is not attempt:
            async def already_detached() -> None:
                pass

            return already_detached()
        terrain_writer, self._terrain_writer = self._terrain_writer, None
        if terrain_writer is not None:
            with cleanup_step(component_errors) if supplied is not None else nullcontext():
                terrain_writer.stop(finished=False)
        terrain, self._terrain = self._terrain, None
        if terrain is not None:
            with cleanup_step(component_errors):
                terrain.stop()
        with cleanup_step(component_errors):
            attempt.clock.stop()
        pending, attempt.pending = attempt.pending, None
        joining = None if pending is None else pending.task
        if joining is asyncio.current_task():
            joining = None
        if supplied is None and joining is not None and not joining.cancelling():
            joining.cancel()
        session, attempt.session = attempt.session, None
        if supplied is None:
            self._attempt = None
        defer_reader_cancel = initiator is not None and initiator.kind == "recv"
        driver, self._owned_dry_session = self._owned_dry_session, None
        close_component(driver)
        movement, self._movement = self._movement, None
        inventory, self._inventory = self._inventory, None
        self._books = None
        item_use, self._item_use = self._item_use, None
        containers, self._containers = self._containers, None
        creative, self._creative = self._creative, None
        enchanting, self._enchanting = self._enchanting, None
        blocks, self._blocks = self._blocks, None
        beds, self._beds = self._beds, None
        collector, self._block_collector = self._block_collector, None
        chat, self._chat = self._chat, None
        self._chat_sender = None
        titles, self._titles = self._titles, None
        boss_bars, self._boss_bars = self._boss_bars, None
        forms, self._forms = self._forms, None
        harvest_tools, self._harvest_tools = self._harvest_tools, None
        close_component(collector)
        close_component(harvest_tools)
        signs, self._signs = self._signs, None
        for component in (signs, boss_bars, forms, beds, blocks, creative, enchanting, containers, chat, titles):
            close_component(component)
        commands, self._commands = self._commands, None
        close_component(commands)
        entities, self._entities = self._entities, None
        fishing, self._fishing = self._fishing, None
        close_component(fishing)
        default_fishing, self._default_fishing = self._default_fishing, None
        close_component(default_fishing)
        player_state, self._player_state = self._player_state, None
        trading, self._trading = self._trading, None
        close_component(trading)
        recipes, self._recipes = self._recipes, None
        recipe_catalog_handler, self._recipe_catalog_handler = self._recipe_catalog_handler, None
        scoreboard, self._scoreboard = self._scoreboard, None
        close_component(scoreboard)
        environment, self._environment = self._environment, None
        feedback, self._feedback = self._feedback, None
        default_feedback, self._default_feedback = self._default_feedback, None
        for component in (feedback, default_feedback, recipe_catalog_handler, environment, recipes, player_state,
                          entities, item_use):
            close_component(component)
        # Cancel the input ticker before draining another component can yield to it.
        movement_errors: list[BaseException] = []
        if movement is not None:
            with cleanup_step(movement_errors):
                movement.close()

        physical = None
        if supplied is not None:
            # Old components are detached. Start closing the link before draining any of them.
            self._closing_supplied = supplied  # Duplicate idle closes can still await this drain.
            self._attempt = None
            physical = supplied.start_close()
            if initiator is None and joining is not None and not joining.cancelling():
                joining.cancel()
            if session is not None and not defer_reader_cancel:
                session.packets._cancel_reader()

        async def drain() -> None:
            drain_errors: list[BaseException] = []
            session_errors: list[BaseException] = []
            if supplied is not None:
                assert physical is not None
                # Physical close is already scheduled and can unblock a send holding an action lock.
                if session is not None and defer_reader_cancel:
                    await initiator.finished.wait()
                    session.packets._cancel_reader()
                with cleanup_step(drain_errors if session is None else session_errors):
                    await physical
                await supplied.wait_for_io()
            if pending is not None:
                if joining is not None:
                    with cleanup_step(drain_errors):
                        await asyncio.wait((joining,))
                    if pending.transport_close_error is not None:
                        drain_errors.append(pending.transport_close_error)
                # The task may have closed reentrantly or ended before starting the handshake.
                if supplied is None:
                    transport = pending.take_transport()
                    if transport is not None:
                        with cleanup_step(drain_errors):
                            await transport.close()
            if player_state is not None:
                with cleanup_step(drain_errors):
                    await player_state.aclose()
            if movement is not None:
                with cleanup_step(movement_errors):
                    await movement.aclose()
                drain_errors.extend(movement_errors)
            if terrain is not None:
                with cleanup_step(drain_errors):
                    await terrain.close()
            if session is not None:
                with cleanup_step(session_errors):
                    await session.close()
            inventory_errors: list[BaseException] = []
            if inventory is not None:
                with cleanup_step(inventory_errors):
                    inventory.close()
                with cleanup_step(inventory_errors):
                    await inventory._wait_for_request_sends()
            if terrain_writer is not None:
                with cleanup_step(drain_errors):
                    await terrain_writer.aclose()
            # Keep the error precedence of the previous nested finally blocks.
            errors = component_errors + inventory_errors + session_errors + drain_errors
            if errors:
                failure, *secondary = errors
                for error in secondary:
                    if error is not failure:
                        failure.add_note(f"another session cleanup step failed: {error!r}")
                raise failure

        return drain()


def _scope_subscription(method: Callable[..., Callable[[], None]]) -> Callable[..., Callable[[], None]]:
    """Run one ``subscribe_*`` method inside the caller's active run scope."""
    parameters = signature(method)

    @wraps(method)
    def scoped(self, *args, **kwargs):
        scope = current_run_scope()
        if scope is None:
            return method(self, *args, **kwargs)
        bound = parameters.bind(self, *args, **kwargs)
        callback = bound.arguments.get("callback")
        if callable(callback):
            bound.arguments["callback"] = scope.wrap(callback)
        if "on_dimension_leave" in parameters.parameters:
            on_dimension_leave = bound.arguments.get("on_dimension_leave")
            if callable(on_dimension_leave):
                bound.arguments["on_dimension_leave"] = scope.wrap(on_dimension_leave)
        return scope.own(method(*bound.args, **bound.kwargs))

    scoped._endpilot_run_scoped = True
    return scoped


def _apply_run_scope_hook() -> None:
    for name, member in vars(Bot).items():
        if name.startswith("subscribe_") and isfunction(member) and not getattr(member, "_endpilot_run_scoped", False):
            setattr(Bot, name, _scope_subscription(member))


_apply_run_scope_hook()
