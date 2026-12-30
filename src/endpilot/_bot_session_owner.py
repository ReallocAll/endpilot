"""Session Owner for the joined player."""

import asyncio
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from inspect import (
    getattr_static, isasyncgenfunction, isawaitable, iscoroutine, iscoroutinefunction,
)
from re import fullmatch
from weakref import ref


from ._join_address import _parse_join_address
from ._join_failure import _note_join_cleanup_failure
from .authentication import (
    BedrockCredentialProvider, DEFAULT_LOCALE, acquire_online_identity,
)
from .blocks import (
    _prepare_block_palette,
)
from .boss_bars import BossBarsHandler
from .chat import (
    IncomingChat,
)
from .client_clock import ClientClock
from .compression import (
    SubmittedMovementInput, TeleportAcknowledgement, _SuppliedCallback, _SuppliedTransport,
    _current_supplied_callback,
)
from .fishing import Fishing, FishingHandler
from .login import (
    JoinSession, SessionEnd, WorldStart, WorldStartDeclined, _PendingOnlineJoin, _SessionEndState,
    _await_join_cleanup, _close_after_failed_join, _validate_join,
)
from .movement import (
    Movement, PredictedLanding,
    PredictionStep,
)
from .qa import PacketTimeline
from .qa_terrain import _TerrainObserver
from .recipes import RecipeCatalogHandler
from .recoverable_error import RecoverableError
from .resource_packs import PackDecisionHandler
from .scoreboard import ScoreboardHandler
from .terrain_storage import TerrainStorage
from .titles import TitlesHandler
from .transport import MessageTransport
from .world_feedback import (
    WorldFeedback, WorldFeedbackHandler,
)


from ._bot_features import SessionFeatures, joined, _default_scoreboard, _DEFAULT_DISPLAY_HANDLER
from ._bot_scope import _scope_subscription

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


class SessionOwner:
    async def join_nethernet(
        self, url: str, *, timeout: float = 30, server_key_sha256: str | None = None,
        timeline: PacketTimeline | None = None, chunk_radius: int | None = None, locale: str = DEFAULT_LOCALE,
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
        chunk_radius: int | None = None, locale: str = DEFAULT_LOCALE, retain_initial_chunks: bool = False,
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
        timeline: PacketTimeline | None = None, chunk_radius: int | None = None, locale: str = DEFAULT_LOCALE,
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
        timeline: PacketTimeline | None = None, chunk_radius: int | None = None, locale: str = DEFAULT_LOCALE,
        load_screen: bool = True, retain_initial_chunks: bool = False, load_announced_terrain: bool = False,
        terrain_storage: TerrainStorage | None = None, on_resource_packs: PackDecisionHandler | None = None,
        credential_provider: BedrockCredentialProvider | None = None,
        on_world_start: Callable[[WorldStart], bool | None] | None = None,
        experimental_dry_navigation: bool = False,
    ) -> None:
        """Join on one already-connected message transport and own it through teardown.

        Transfer ownership when this coroutine starts on an idle Client and its
        synchronous validation succeeds. Keep the transport at the point before
        the first Bedrock message. The logical address is used verbatim in login.
        Credential acquisition precedes the game handshake deadline.
        Experimental dry navigation is opt-in (default off), for an explicit
        offline protocol 2225 test session. It does not confirm arrival.
        """
        if type(experimental_dry_navigation) is not bool:
            raise TypeError("experimental dry navigation flag must be a bool")
        if experimental_dry_navigation and (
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
            _supplied_transport=transport, experimental_dry_navigation=experimental_dry_navigation,
        )

    @property
    def _session(self) -> JoinSession | None:
        attempt = self._attempt
        return None if attempt is None else attempt.session

    async def _join_session(
        self, connect, *endpoint, timeout: float, credential_provider: BedrockCredentialProvider | None,
        chunk_radius: int | None, locale: str, load_announced_terrain: bool = False,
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
            if protocol is not None:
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
                if self._live.owned_dry_session is not None:
                    self._publish_spawn("initial")
                else:
                    self._live.player_state._start_spawn_observation(self._publish_spawn)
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
        joined(self._live.blocks)
        if self._live.terrain is None:
            self._live.terrain = _TerrainObserver(self._live.blocks)

    def _create_builtin_handler[
        Handler: (ScoreboardHandler, BossBarsHandler, TitlesHandler, WorldFeedbackHandler, IncomingChat, FishingHandler,
                  RecipeCatalogHandler)
    ](
        self, session: JoinSession, create: Callable[[], Handler], name: str, *,
        borrowed_default: WorldFeedback | Fishing | None = None,
    ) -> Handler:
        attempt = self._attempt
        # A factory can close the Client reentrantly and then return a detached handler.
        owned = (self._live.scoreboard, self._live.boss_bars, self._live.titles)
        other_owned = (self._live.feedback, self._live.default_feedback, self._live.chat, self._live.fishing, self._live.default_fishing,
                       self._live.recipe_catalog_handler)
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
        self._live.assemble(self, session, locale, load_announced_terrain, terrain_storage)

    async def wait_for_server_disconnect(self, timeout: float = 15):
        return await joined(self._session).wait_for_server_disconnect(timeout)

    @_scope_subscription
    def subscribe_error(self, callback: Callable[[RecoverableError], None]) -> Callable[[], None]:
        """Observe future recoverable inbound parse errors synchronously.

        Register before or after joining. The subscription follows this Client across joins.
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

    @_scope_subscription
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
        if self._live.movement is not None and result.kind != "local_close":
            cause = None
            if self._session is not None:
                _, cause = self._session.packets._reader_end_result()
            self._live.movement._end_session(cause)
        if self._live.terrain_writer is not None:
            self._live.terrain_writer.stop(finished=result.kind == "local_close")
        self._placement_completion_observers.clear()
        self._entity_placement_completion_observers.clear()
        if self._live.player_state is not None:
            self._live.player_state._end_experience_observation()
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
        joined(state)
        return await state.wait(timeout)

    async def wait_for_input_end(self) -> None:
        """Wait for the session's scheduled input to stop, or raise its send failure."""
        await joined(self._live.movement).wait_for_input_end()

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

    @_scope_subscription
    def subscribe_ticks(self, callback: Callable[[int], None]) -> Callable[[], None]:
        """Call back synchronously on future executed client ticks, including during loading.

        Each call receives the current count from get_tick(). The subscription ends
        when the connection's clock stops. The returned function unsubscribes sooner.
        Raise RuntimeError without an active connection.
        """
        return self._require_clock().subscribe_ticks(callback)

    @_scope_subscription
    def subscribe_teleport_acknowledgements(
        self, callback: Callable[[TeleportAcknowledgement], None],
    ) -> Callable[[], None]:
        """Observe future teleport acknowledgements submitted on the joined connection.

        The synchronous callback receives the encoded frame's client tick and
        position. The event describes local submission to the transport.
        The returned function unsubscribes. Subscriptions end with the session.
        """
        return self._require_current_session().packets._subscribe_teleport_acknowledgements(callback)

    @_scope_subscription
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
        return self._require_current_session().packets._subscribe_movement_inputs(callback)

    @_scope_subscription
    def subscribe_predicted_landings(self, callback: Callable[[PredictedLanding], None]) -> Callable[[], None]:
        """Observe submitted local landings from ordinary stationary standing jumps.

        Match the immutable event's jump_tick to the tick returned by jump().
        A result requires known full support and observed space for the jump.
        The event describes local prediction. Server observations are available
        separately through movement_state.on_ground. The returned function
        unsubscribes, and subscriptions end with the joined session.
        """
        movement, _ = self._require_prediction_session()
        return movement._subscribe_predicted_landings(callback)

    def _require_current_session(self) -> JoinSession:
        session = self._session
        if session is None or self._session_end_state is not session._end_state or self.session_end is not None:
            raise RuntimeError("player has not joined")
        return session

    def _require_prediction_session(self) -> tuple[Movement, _SessionEndState]:
        session = self._require_current_session()
        return joined(self._live.movement), session._end_state

    @_scope_subscription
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

        Observe player input here, but use Client actions to send it.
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
        terrain_writer, self._live.terrain_writer = self._live.terrain_writer, None
        if terrain_writer is not None:
            with cleanup_step(component_errors) if supplied is not None else nullcontext():
                terrain_writer.stop(finished=False)
        terrain, self._live.terrain = self._live.terrain, None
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
        # Detach every feature before calling user-provided close handlers. A
        # reentrant join must never have its new handlers drained by this one.
        retired, self._live = self._live, SessionFeatures()
        close_component(retired.owned_dry_session)
        movement, player_state, inventory = retired.movement, retired.player_state, retired.inventory
        retired.stop_handlers(close_component)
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
