"""Public player entry point; game state delegates to the relevant feature."""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from inspect import (
    isasyncgenfunction, isawaitable, iscoroutinefunction,
)
from typing import Literal, cast
from uuid import UUID


from .authentication import (
    OfflineIdentity, SubmittedClientSettings, _OnlineIdentity,
)
from .biome_data import BiomeDefinition
from .boss_bars import BossBarsFactory
from .chat import (
    IncomingChatFactory, ManagedChatSigner, ManagedChatVerifier,
)
from .compression import (
    _SuppliedTransport,
)
from .entity_registry import EntityRegistrySnapshot
from .fishing import FishingFactory
from .item_registry import ItemRegistrySnapshot
from .login import (
    SessionEnd, _SessionEndState,
)
from .movement import (
    ForwardInput,
)
from .placement import (
    EntityPlacementResult, PlacementResult,
)
from .recipes import RecipeCatalogFactory
from .recoverable_error import RecoverableError
from .resource_packs import PackDecisionHandler, ResourcePackIndex
from .scoreboard import ScoreboardFactory
from .skin import Skin
from .titles import TitlesFactory
from .protocol import DEFAULT_PROTOCOL, Protocol
from .world_feedback import (
    WorldFeedbackFactory,
)


from ._bot_features import SessionFeatures, _default_scoreboard, _DEFAULT_DISPLAY_HANDLER, _DefaultDisplayHandler
from ._bot_session_owner import SessionOwner, _ConnectionAttempt
from ._bot_world_events import WorldEvents
from ._bot_player_controls import PlayerControls
from ._bot_terrain_access import TerrainAccess
from ._bot_inventory_access import InventoryAccess
from ._bot_container_access import ContainerAccess
from ._bot_block_actions import BlockActions
from ._bot_communication import Communication
from ._bot_player_status import PlayerStatus
from ._bot_entity_access import EntityAccess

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


class Client(SessionOwner, WorldEvents, PlayerControls, TerrainAccess, InventoryAccess, ContainerAccess, BlockActions, Communication, PlayerStatus, EntityAccess):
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
        self._plugins: dict[int, Callable[["Client"], object]] = {}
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
        self._live = SessionFeatures()
        self._placement_completion_observers: dict[object, tuple[Callable[[PlacementResult], None], bool]] = {}
        self._entity_placement_completion_observers: dict[
            object, tuple[Callable[[EntityPlacementResult], None], bool]
        ] = {}
        self._boss_bars_factory = (_DEFAULT_DISPLAY_HANDLER if boss_bars is True
                                   else cast(BossBarsFactory, boss_bars) if callable(boss_bars) else None)
        self._chat_factory: Literal[True] | IncomingChatFactory | None = (
            True if chat is True else cast(IncomingChatFactory, chat) if callable(chat) else None
        )
        self._titles_factory = (_DEFAULT_DISPLAY_HANDLER if titles is True
                                else cast(TitlesFactory, titles) if callable(titles) else None)
        self._fishing_factory: Literal[True] | FishingFactory | None = (
            True if fishing is True else cast(FishingFactory, fishing) if callable(fishing) else None
        )
        self._recipe_catalog_option: Literal[True] | RecipeCatalogFactory | None = (
            True if recipe_catalog is True else cast(RecipeCatalogFactory, recipe_catalog) if callable(recipe_catalog) else None
        )
        self._scoreboard_factory = (_default_scoreboard if scoreboard is True
                                    else cast(ScoreboardFactory, scoreboard) if callable(scoreboard) else None)
        self._feedback_factory: Literal[True] | WorldFeedbackFactory | None = (
            True if feedback is True else cast(WorldFeedbackFactory, feedback) if callable(feedback) else None
        )

    def load_plugin(self, plugin: Callable[["Client"], object]) -> None:
        """Run a synchronous plugin on this Client once, including before joining.

        Registration follows the callable's identity and survives reconnects.
        An exception or awaitable result removes the registration so the caller
        can retry. The plugin is responsible for cleanup of its own side effects.
        A returned awaitable stays under its creator's management.
        """
        _validate_plugin(plugin)
        self._load_plugin(plugin)

    def load_plugins(self, plugins: Iterable[Callable[["Client"], object]]) -> None:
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

    def _load_plugin(self, plugin: Callable[["Client"], object]) -> None:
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
        """Return this Client's resource-pack handler for joins without an explicit handler."""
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
