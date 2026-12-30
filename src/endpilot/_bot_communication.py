"""Communication for the joined player."""

from collections.abc import Callable, Sequence
from re import Pattern
from typing import Literal

from bedrock_protocol import CommandOutputPacket, v898

from .blocks import (
    BlockEntityUpdate,
)
from .chat import (
    ChatMatch, ChatMessage, ChatPatterns, DisplayMatch, IncomingChat, TextEvent,
    TextPacketType, TextTranslations,
)
from .commands import CommandCatalog, CommandCompletion
from .titles import TitleEvent, TitleKind, TitlesHandler


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class Communication:
    @property
    def managed_chat_enabled(self) -> bool | None:
        """Server-advertised chat mode, or None when the player is not joined."""
        return None if self._live.chat_sender is None else self._live.chat_sender.managed_chat_enabled

    async def send_chat(self, message: str) -> None:
        """Submit a chat packet; server delivery is not implied."""
        await joined(self._live.chat_sender).send(message)

    async def send_whisper(self, recipient: str, message: str) -> None:
        """Submit a private chat command addressed to one literal player name."""
        if self._live.chat_sender is None or self._session is None:
            raise RuntimeError("player has not joined")
        await self._live.chat_sender.send_whisper(
            recipient, message, player_uuid=self.identity.uuid,
            player_unique_id=self._session.player_unique_id,
        )

    async def wait_for_chat(self, *, author: str | None = None, timeout: float = 15) -> ChatMessage:
        """Wait for a new player chat relayed by the server."""
        return await self._require_chat().wait_for_message(author=author, timeout=timeout)

    @_scope_subscription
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

    @_scope_subscription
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

    @_scope_subscription
    def subscribe_display_match(
        self, name_or_id: str | int, callback: Callable[[DisplayMatch], None],
    ) -> Callable[[], None]:
        """Run a synchronous callback for display pattern completions in this session.

        Select a registered pattern by ID or all registered patterns of a given
        name. The returned unsubscribe function can be called more than once.
        """
        return self._require_chat().subscribe_display_match(name_or_id, callback)

    @_scope_subscription
    def subscribe_chat_match(
        self, name_or_id: str | int, callback: Callable[[ChatMatch], None],
    ) -> Callable[[], None]:
        """Run a synchronous callback for pattern completions and return an idempotent unsubscribe."""
        return self._require_chat().subscribe_match(name_or_id, callback)

    def _require_chat(self) -> IncomingChat:
        if self._live.chat is not None:
            return self._live.chat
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

    @_scope_subscription
    def subscribe_titles(
        self, callback: Callable[[TitleEvent], None], *, kind: TitleKind | None = None,
    ) -> Callable[[], None]:
        """Run a synchronous callback for matching titles and return an idempotent unsubscribe."""
        return self._require_titles().subscribe(callback, kind=kind)

    def _require_titles(self) -> TitlesHandler:
        if self._live.titles is not None:
            return self._live.titles
        session = self._session
        if self._titles_factory is None and session is not None and self._session_end_state is session._end_state:
            raise RuntimeError("titles are disabled")
        raise RuntimeError("player has not joined")

    @property
    def command_catalog(self) -> CommandCatalog | None:
        """Return the latest immutable command advertisement, if available."""
        commands = self._live.commands
        return None if commands is None else commands.command_catalog

    @property
    def commands_enabled(self) -> bool | None:
        """Return the server's command-enabled flag for this session, if known."""
        commands = self._live.commands
        return None if commands is None else commands.commands_enabled

    def complete_command_name(self, prefix: str) -> tuple[str, ...] | None:
        """Complete the first command word from the current advertisement."""
        commands = self._live.commands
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
        commands = self._live.commands
        if commands is None:
            return None
        players = () if self._live.entities is None else tuple(self._live.entities.roster.members.values())
        return commands.complete_command_with_span(text, (player.name for player in players))

    async def send_command(self, command: str) -> None:
        """Submit a player command, accepting an optional leading slash."""
        await joined(self._live.commands).send(command)

    async def execute_command(self, command: str, *, timeout: float = 15):
        """Submit a player command and observe the next command-style server text.

        The text has no request ID and does not prove the command took effect.
        """
        return await joined(self._live.commands).execute(command, timeout=timeout)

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
        if self._live.commands is None:
            raise ConnectionError("player is not connected")
        return await self._live.commands.execute_output(command, timeout=timeout)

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
        commands, blocks = self._live.commands, self._live.blocks
        if commands is None or blocks is None:
            raise ConnectionError("player is not connected")
        return await commands.set_command_block(
            blocks, position, command, timeout=timeout, mode=mode, always_active=always_active,
            conditional=conditional, track_output=track_output,
        )

    @property
    def health(self) -> float | None:
        """Latest server-reported health; None until a health packet arrives."""
        return joined(self._live.player_state).health

    async def wait_for_health_update(self, timeout: float = 15) -> float:
        return await joined(self._live.player_state).wait_for_health_update(timeout)

    @property
    def hunger(self) -> float | None:
        """Latest server-reported food level, or None until observed."""
        return joined(self._live.player_state).hunger

    @property
    def experience_level(self) -> int | None:
        """Latest server-reported local-player experience level."""
        return joined(self._live.player_state).experience_level
