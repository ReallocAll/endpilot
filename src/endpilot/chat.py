"""Player chat, server text observations and ordered regex matches."""

import asyncio
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import count
from types import MappingProxyType
from typing import Literal, Protocol
from uuid import UUID

from bedrock_protocol import ChatPacket, TextPacketType

from .authentication import _validate_locale
from .commands import _command_request
from .compression import PacketConnection
from .protocol import RawPacket
from .resource_packs import ResourcePackIndex


type ChatPatterns = str | re.Pattern[str] | Sequence[str | re.Pattern[str]]

_COMMAND_BREAKS = "\r\n\0"
_SELECTOR = r"@(?:initiator|[aenprs])(?![A-Za-z0-9])"
_RECIPIENT_SELECTOR = re.compile(_SELECTOR)
_MESSAGE_PARTS = re.compile(
    r'"(?:\\(?:.|$)|[^"\\])*"?'
    rf"|'{_SELECTOR}'|(?P<selector>(?<!\\){_SELECTOR})"
)
_TEXT_OBJECT_KINDS = (
    TextPacketType.TEXT_OBJECT, TextPacketType.TEXT_OBJECT_WHISPER,
    TextPacketType.TEXT_OBJECT_ANNOUNCEMENT,
)
_LITERAL_TEXT_KINDS = (TextPacketType.RAW, TextPacketType.SYSTEM_MESSAGE, TextPacketType.TIP)
_LOCALIZED_KEY_PREFIX = re.compile(r"((?:§[0-9A-Za-z])*)%")
_TRANSLATION_SLOT = re.compile(r"%%[0-9]*|%[A-Za-z0-9]")
_NATIVE_TRANSLATION_SLOT = re.compile(
    r"%(?:s|(?P<position>[1-9][0-9]*)\$(?P<format>[sd])|%(?:[1-9][0-9]*)|(?=[%A-Za-z0-9.$+\-#]))",
)
_DECIMAL_ARGUMENT = re.compile(r"0|-?[1-9][0-9]*")
_MAX_LANG_BYTES = 2 * 1024 * 1024
_MAX_RAWTEXT_CHARS = 128 * 1024
_MAX_RAWTEXT_DEPTH = 32


def _contains_message_selector(message: str) -> bool:
    # BDS shields double-quoted text, a single-quoted selector token, and
    # a selector prefixed with a backslash. Apostrophes in prose are literal.
    return any(part.lastgroup == "selector" for part in _MESSAGE_PARTS.finditer(message))


def _author_without_reset(author: str) -> str:
    # BDS appends a formatting reset to relayed player chat author names.
    return author.removesuffix("\u00a7r")


@dataclass(frozen=True, slots=True)
class ManagedChatMetadata:
    """Transport metadata; sender_id is a service ID, not an Xbox XUID."""

    sender_id: str | None
    room_id: str | None
    message_id: str | None
    key_id: str | None
    signature_status: Literal["unsigned", "unverified", "verified"]
    name_prefix: str | None = None
    name_postfix: str | None = None
    message_prefix: str | None = None
    message_postfix: str | None = None


class ManagedChatUnavailable(RuntimeError):
    """The current session has no authorized way to submit managed chat."""


class ManagedChatSigner(Protocol):
    """Host-owned adapter for an authorized, active Mojang Chat Service session."""

    async def __call__(self, message: str, /, *, xuid: str) -> ChatPacket.SignedChat:
        """Return the service envelope unchanged, or fail without sending chat."""
        ...


class ManagedChatVerifier(Protocol):
    """Verify a signed payload through an authorized service implementation."""

    def __call__(self, signed_chat: ChatPacket.SignedChat, /) -> bool:
        """Check the service signature with keys from a trusted source."""
        ...


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """A chat entry observed by the current player."""

    author: str | None
    message: str | None
    kind: Literal["chat", "whisper", "join", "leave", "death", "server", "command"] = "chat"
    translation_key: str | None = None
    params: tuple[str, ...] | None = None
    raw_message: str | None = None
    successful: bool | None = None
    managed_chat: ManagedChatMetadata | None = None


@dataclass(frozen=True, slots=True)
class TextEvent:
    """Text as delivered by the server, with the fields of its wire variant."""

    kind: TextPacketType | int
    message: str
    localize: bool
    author: str | None = None
    params: tuple[str, ...] | None = None
    xuid: str = ""
    platform_id: str = ""
    filtered_message: str | None = None
    managed_chat: ManagedChatMetadata | None = None

    @property
    def text_object(self) -> object | None:
        """Decode text-object JSON on demand, retaining the original message."""
        if self.kind in _TEXT_OBJECT_KINDS:
            return json.loads(self.message)
        return None

    def resolve_text(self, *, locale: str, resource_pack_index: ResourcePackIndex | None) -> str | None:
        """Resolve literal text and rawtext translations from a session's effective resource packs.

        Pass the index of the session that received this event. Translation uses
        the exact Bedrock locale and returns None if the full text is unavailable.
        """
        if self.kind in _TEXT_OBJECT_KINDS and not self.localize:
            return _resolve_rawtext(self.message, locale, resource_pack_index)
        return _text_content(self)


@dataclass(frozen=True, slots=True, eq=False)
class TextTranslations:
    """A local language table with an optional receiving session's effective overlay."""

    _templates: Mapping[str, str] = field(repr=False)

    @classmethod
    def from_lang(cls, *, locale: str, vanilla_lang: bytes,
                  resource_pack_index: ResourcePackIndex | None = None) -> "TextTranslations":
        """Parse caller-supplied base bytes and any effective pack file for this locale."""
        _validate_locale(locale)
        templates = _read_vanilla_translations(vanilla_lang)
        if resource_pack_index is not None:
            try:
                templates.update(_read_translations(locale, resource_pack_index, vanilla_syntax=True))
            except KeyError:
                pass  # The effective stack has no language file for this locale.
            except ValueError:
                templates.clear()  # An invalid effective file leaves translation precedence unknown.
        return cls(MappingProxyType(templates))

    def _template(self, key: str) -> str:
        if prefix := _LOCALIZED_KEY_PREFIX.match(key):
            return prefix[1] + self._templates[key[prefix.end():]]
        return self._templates[key]

    def resolve(self, event: TextEvent) -> str | None:
        """Format the entire observed event when its text and arguments are available."""
        if event.kind in _TEXT_OBJECT_KINDS and not event.localize:
            return _render_rawtext(event.message, self._template, syntax="rawtext")
        if event.kind == TextPacketType.TRANSLATE and event.localize:
            try:
                template = self._template(event.message)
            except KeyError:
                return None
            return _format_native_translation(template, event.params or ())
        if not event.localize and event.kind in (TextPacketType.ANNOUNCEMENT, TextPacketType.WHISPER):
            return event.message
        return _text_content(event)


def _text_content(event: TextEvent, *, include_text_objects: bool = False) -> str | None:
    if event.localize:
        return None
    if (metadata := event.managed_chat) is not None:
        body = f"{metadata.message_prefix or ''}{event.message}{metadata.message_postfix or ''}"
        if event.author is None:
            return body
        author = f"{metadata.name_prefix or ''}{event.author}{metadata.name_postfix or ''}"
        return f"<{author}> {body}"
    if event.kind == TextPacketType.CHAT and event.author is not None:
        return f"<{_author_without_reset(event.author)}> {event.message}"
    if event.kind in _LITERAL_TEXT_KINDS:
        return event.message
    if include_text_objects and event.kind in _TEXT_OBJECT_KINDS:
        return _literal_rawtext(event.message)
    return None


def _rawtext_object(pairs):
    node = dict(pairs)
    if len(node) != len(pairs):
        raise ValueError("duplicate rawtext member")
    return node


def _literal_rawtext(message: str) -> str | None:
    try:
        value = json.loads(message, object_pairs_hook=_rawtext_object)
    except (ValueError, RecursionError):
        return None
    return _literal_rawtext_value(value)


def _literal_rawtext_value(value: object) -> str | None:
    pending = [value]
    parts = []
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or len(node) != 1:
            return None
        if isinstance(text := node.get("text"), str):
            parts.append(text)
        elif isinstance(children := node.get("rawtext"), list):
            pending.extend(reversed(children))
        else:
            return None
    return "".join(parts)


def _chat_rawtext(message: str) -> dict | None:
    if len(message) > _MAX_RAWTEXT_CHARS:
        return None
    try:
        value = json.loads(message, object_pairs_hook=_rawtext_object)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _rawtext_translation(value: dict) -> tuple[str, tuple[str, ...]] | None:
    if value.keys() == {"rawtext"}:
        nodes = value["rawtext"]
        if not isinstance(nodes, list) or len(nodes) != 1:
            return None
        node = nodes[0]
    else:
        node = value
    if not isinstance(node, dict):
        return None
    if not (node.keys() in ({"translate"}, {"translate", "with"}) and isinstance(key := node["translate"], str)):
        return None
    args = node.get("with", [])
    if isinstance(args, list) and all(isinstance(arg, str) for arg in args):
        return key, tuple(args)
    if (isinstance(args, dict) and args.keys() == {"rawtext"} and isinstance(nodes := args["rawtext"], list)
            and all(isinstance(part, dict) and part.keys() == {"text"} and isinstance(part["text"], str)
                    for part in nodes)):
        return key, tuple(part["text"] for part in nodes)
    return None


def _read_translations(locale: str, index: ResourcePackIndex | None, *, vanilla_syntax: bool = False) -> dict[str, str]:
    _validate_locale(locale)
    if index is None:
        raise ValueError("resource-pack translations are unavailable")
    data = index.read(f"texts/{locale}.lang")
    if len(data) > _MAX_LANG_BYTES or (not vanilla_syntax and data.startswith(b"\xef\xbb\xbf")):
        raise ValueError("unsupported language file")
    translations = {}
    encoding = "utf-8-sig" if vanilla_syntax else "utf-8"
    for line in data.decode(encoding).split("\n"):
        line = line.removesuffix("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if vanilla_syntax:
            key = key.rstrip(" \t")
        if not separator or not key or key != key.strip() or key in translations:
            raise ValueError("invalid or duplicate language key")
        translations[key] = value.partition("\t#")[0]
    return translations


def _read_vanilla_translations(data: bytes) -> dict[str, str]:
    if len(data) > _MAX_LANG_BYTES:
        raise ValueError("unsupported language file size")
    translations: dict[str, str] = {}
    seen = set()
    for line in data.removeprefix(b"\xef\xbb\xbf").split(b"\n"):
        raw_key, separator, value = line.removesuffix(b"\r").partition(b"=")
        raw_key = raw_key.rstrip(b" \t")
        if not separator or not raw_key or raw_key != raw_key.strip() or raw_key.startswith(b"#"):
            continue
        try:
            key = raw_key.decode("utf-8")
            if key != key.strip():
                continue
            if key in seen:
                translations.pop(key, None)
                continue
            seen.add(key)
            translations[key] = value.partition(b"\t#")[0].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return translations


def _fill_translation(template: str, args: Sequence[str], budget: int, *,
                      syntax: Literal["pack", "rawtext", "native"] = "pack") -> str:
    parts = []
    numbered = None
    sequential_index = 0
    end = 0
    slots = _TRANSLATION_SLOT if syntax == "pack" else _NATIVE_TRANSLATION_SLOT
    for match in slots.finditer(template):
        slot = match.group()
        is_numbered = slot != "%s"
        if numbered is not None and numbered != is_numbered:
            raise ValueError("mixed translation slot formats")
        numbered = is_numbered
        if slot == "%s":
            index = sequential_index
            sequential_index += 1
        elif syntax == "pack" and slot.startswith("%%") and len(slot) == 3 and slot[-1] in "123456789":
            index = int(slot[-1]) - 1
        elif syntax != "pack" and match["position"] is not None:
            index = int(match["position"]) - 1
        elif syntax == "rawtext" and slot.startswith("%%"):
            index = int(slot[2:]) - 1
        else:
            raise ValueError("unsupported translation slot")
        if index >= len(args):
            raise ValueError("missing translation argument")
        value = args[index]
        if syntax != "pack" and match["format"] == "d" and _DECIMAL_ARGUMENT.fullmatch(value) is None:
            raise ValueError("unresolved decimal translation argument")
        budget -= match.start() - end + len(value)
        if budget < 0:
            raise ValueError("expanded translation exceeds the text limit")
        parts.extend((template[end:match.start()], value))
        end = match.end()
    if syntax == "pack" and not numbered and sequential_index != len(args):
        raise ValueError("extra sequential translation argument")
    if len(template) - end > budget:
        raise ValueError("expanded translation exceeds the text limit")
    parts.append(template[end:])
    return "".join(parts)


def _format_native_translation(template: str, args: tuple[str, ...]) -> str | None:
    budget = _MAX_RAWTEXT_CHARS - sum(map(len, args), len(template))
    if budget < 0:
        return None
    try:
        return _fill_translation(template, args, budget, syntax="native")
    except ValueError:
        return None


def _resolve_rawtext(message: str, locale: str, index: ResourcePackIndex | None) -> str | None:
    translations = None

    def template_for(key):
        nonlocal translations
        if translations is None:
            translations = _read_translations(locale, index)
        return translations[key]

    return _render_rawtext(message, template_for)


def _render_rawtext(message: str, template_for: Callable[[str], str], *,
                    syntax: Literal["pack", "rawtext"] = "pack") -> str | None:
    if len(message) > _MAX_RAWTEXT_CHARS:
        return None
    # Count templates and intermediate strings so nested substitutions have
    # bounded work even when a slot is repeated or unused.
    budget = _MAX_RAWTEXT_CHARS

    def spend(characters: int) -> None:
        nonlocal budget
        budget -= characters
        if budget < 0:
            raise ValueError("rawtext exceeds the text limit")

    def resolve(node: object, depth: int) -> str:
        if depth > _MAX_RAWTEXT_DEPTH or not isinstance(node, dict):
            raise ValueError("invalid rawtext node")
        if node.keys() == {"text"} and isinstance(value := node["text"], str):
            spend(len(value))
            return value
        if node.keys() == {"rawtext"} and isinstance(children := node["rawtext"], list):
            return "".join(resolve(child, depth + 1) for child in children)
        if node.keys() not in ({"translate"}, {"translate", "with"}) or not isinstance(
            key := node["translate"], str,
        ):
            raise ValueError("unresolved rawtext node")
        template = template_for(key)
        spend(len(template))
        with_value = node.get("with", [])
        if isinstance(with_value, list) and all(isinstance(arg, str) for arg in with_value):
            args = with_value
        elif (isinstance(with_value, dict) and with_value.keys() == {"rawtext"}
              and isinstance(children := with_value["rawtext"], list)):
            args = [resolve(child, depth + 1) for child in children]
        else:
            raise ValueError("invalid translate arguments")
        value = _fill_translation(template, args, budget, syntax=syntax)
        spend(len(value))
        return value

    try:
        return resolve(json.loads(message, object_pairs_hook=_rawtext_object), 0)
    except (KeyError, ValueError, RecursionError):
        return None


@dataclass(frozen=True, slots=True)
class ChatMatch:
    """The messages and regex matches in the order of a completed chat pattern."""

    pattern_id: int
    name: str
    messages: tuple[ChatMessage, ...]
    matches: tuple[re.Match[str], ...]


@dataclass(frozen=True, slots=True)
class DisplayMatch:
    """The source events and regex captures for a completed display pattern."""

    pattern_id: int
    name: str
    events: tuple[TextEvent, ...]
    matches: tuple[re.Match[str], ...]


type _DisplayTextSource = str | TextTranslations | None


def _display_text_source(locale: str | None, translations: TextTranslations | None) -> _DisplayTextSource:
    if translations is not None:
        if locale is not None:
            raise ValueError("locale and translations are mutually exclusive")
        if not isinstance(translations, TextTranslations):
            raise TypeError("translations must be a TextTranslations resolver")
        return translations
    if locale is not None:
        _validate_locale(locale)
    return locale


@dataclass(slots=True)
class _IncomingText:
    """Share one packet's content across display patterns and content waits."""

    event: TextEvent
    resource_pack_index: ResourcePackIndex | None
    _contents: dict[_DisplayTextSource, str | None] = field(default_factory=dict)
    _player_message: ChatMessage | None = field(default=None, init=False)

    def content(self, source: _DisplayTextSource, *, include_text_objects: bool = True) -> str | None:
        if source is None and not include_text_objects:
            return _text_content(self.event)
        if source not in self._contents:
            if isinstance(source, TextTranslations):
                content = source.resolve(self.event)
            elif source is None:
                content = _text_content(self.event, include_text_objects=True)
            else:
                content = self.event.resolve_text(locale=source, resource_pack_index=self.resource_pack_index)
            self._contents[source] = content
        return self._contents[source]

    def player_message(self) -> ChatMessage | None:
        event = self.event
        if event.kind != TextPacketType.CHAT:
            return None
        if self._player_message is None:
            author = event.author
            if author is not None and event.managed_chat is None:
                author = _author_without_reset(author)
            self._player_message = ChatMessage(author, event.message, managed_chat=event.managed_chat)
        return self._player_message

    def chat_message(self, translations: TextTranslations | None) -> ChatMessage | None:
        event = self.event
        if event.kind == TextPacketType.CHAT:
            return self.player_message()
        author = _author_without_reset(event.author) if event.author is not None else None
        if event.kind in (TextPacketType.RAW, TextPacketType.SYSTEM_MESSAGE,
                          TextPacketType.WHISPER, TextPacketType.ANNOUNCEMENT):
            kind = "whisper" if event.kind == TextPacketType.WHISPER else "server"
            if not event.localize:
                return ChatMessage(author, event.message, kind)
            text = TextEvent(TextPacketType.TRANSLATE, event.message, localize=True, params=event.params)
            message = translations.resolve(text) if translations is not None else None
            return ChatMessage(author, message, kind, event.message, event.params)
        if event.kind == TextPacketType.TRANSLATE:
            translation = (event.message, event.params or ())
            rendered = self.content(translations) if event.localize else event.message
        elif event.kind in _TEXT_OBJECT_KINDS:
            value = _chat_rawtext(event.message)
            if value is None:
                return None
            translation = _rawtext_translation(value)
            rendered = self.content(translations)
            if event.localize and translations is not None:
                rendered = _render_rawtext(event.message, translations._template, syntax="rawtext")
            if translation is None:
                kind = "whisper" if event.kind == TextPacketType.TEXT_OBJECT_WHISPER else "server"
                literal = _literal_rawtext_value(value)
                if literal is not None:
                    return ChatMessage(author, literal, kind)
                return ChatMessage(author, rendered, kind, raw_message=event.message)
        else:
            return None
        key, params = translation
        prefix = _LOCALIZED_KEY_PREFIX.match(key)
        normalized_key = key if prefix is None else key[prefix.end():]
        if event.kind == TextPacketType.TEXT_OBJECT and normalized_key.startswith("commands."):
            kind = "command"
        elif normalized_key == "multiplayer.player.joined":
            kind = "join"
        elif normalized_key == "multiplayer.player.left":
            kind = "leave"
        elif normalized_key.startswith("death."):
            kind = "death"
        else:
            kind = "whisper" if event.kind == TextPacketType.TEXT_OBJECT_WHISPER else "server"
        return ChatMessage(author, rendered, kind, key, params)


@dataclass(slots=True)
class _RegisteredPattern[T]:
    name: str
    patterns: tuple[re.Pattern[str], ...]
    repeat: bool
    text_source: _DisplayTextSource = None
    events: list[T] = field(default_factory=list)
    matches: list[re.Match[str]] = field(default_factory=list)


class IncomingChat:
    """Session-local observation of incoming chat and display text."""

    def __init__(
        self, packets: PacketConnection, *, resource_pack_index: ResourcePackIndex | None = None,
        translations: TextTranslations | None = None, managed_chat_verifier: ManagedChatVerifier | None = None,
    ):
        self.packets = packets
        self._resource_pack_index = resource_pack_index
        self._translations = translations
        self._text = packets.protocol.binding.packets[9]
        self._managed = packets.protocol.binding.packets.get(ChatPacket.ID)
        self._packet_ids = ((self._text.ID, self._managed.ID) if self._managed is not None else (self._text.ID,))
        self._managed_chat_verifier = managed_chat_verifier
        self._pattern_ids = count(1)
        self._patterns: dict[int, _RegisteredPattern[ChatMessage]] = {}
        self._display_patterns: dict[int, _RegisteredPattern[TextEvent]] = {}
        self._completed: list[ChatMatch] = []
        self._display_completed: list[DisplayMatch] = []
        self._subscriptions_closed = False
        self._message_observers: list[Callable[[ChatMessage], None]] = []
        self._text_observers: list[Callable[[_IncomingText], None]] = []
        self._match_observers: list[Callable[[ChatMatch], None]] = []
        self._display_match_observers: list[Callable[[DisplayMatch], None]] = []
        self._content_waits: set[asyncio.Future[str]] = set()
        self._last_text: tuple[RawPacket, _IncomingText | BaseException | None] | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._unsubscribe_reader_end: Callable[[], None] | None = None

    def _start(self) -> None:
        if self._unsubscribe is None:
            # A disconnect can precede the first subscription while the reader is still running.
            self._unsubscribe = self.packets.subscribe_raw(self._on_packet)
            self._unsubscribe_reader_end = self.packets.subscribe_reader_end(self._end_subscriptions)

    async def wait_for_message(self, *, author: str | None = None, timeout: float = 15) -> ChatMessage:
        """Wait for the next server-relayed player chat; ignore system text and other authors."""
        received = None

        def matches(raw: RawPacket) -> bool:
            nonlocal received
            incoming = self._read_text(raw)
            message = incoming.player_message() if incoming is not None else None
            if message is None or (author is not None and message.author != author):
                return False
            received = message
            return True

        await self.packets.wait_for_packet(self._packet_ids, match=matches, timeout=timeout)
        assert received is not None
        return received

    async def wait_for_text(
        self, *, kind: TextPacketType | None = None, author: str | None = None,
        message: str | re.Pattern[str] | None = None, timeout: float = 15,
    ) -> TextEvent:
        if message is not None and not (
            isinstance(message, str) or isinstance(message, re.Pattern) and isinstance(message.pattern, str)
        ):
            raise TypeError("message must be a string, a compiled string regex, or None")

        received = None

        def matches(raw: RawPacket) -> bool:
            nonlocal received
            incoming = self._read_text(raw)
            if incoming is None:
                return False
            event = incoming.event
            if not self._matches_text(event.kind, event.author, kind, author):
                return False
            if isinstance(message, str) and event.message != message:
                return False
            if isinstance(message, re.Pattern) and message.search(event.message) is None:
                return False
            received = event
            return True

        await self.packets.wait_for_packet(self._packet_ids, match=matches, timeout=timeout)
        assert received is not None
        return received

    async def wait_for_content(
        self, *matchers: str | re.Pattern[str] | Sequence[str | re.Pattern[str]], timeout: float = 15,
        include_text_objects: bool = False, locale: str | None = None, translations: TextTranslations | None = None,
    ) -> str:
        """Return the first matching text using the selected translation source."""
        source = _display_text_source(locale, translations)
        alternatives = tuple(
            item for matcher in matchers
            for item in (matcher if isinstance(matcher, Sequence)
                         and not isinstance(matcher, (str, bytes, bytearray)) else (matcher,))
        )
        if not alternatives:
            raise ValueError("provide at least one text matcher")
        if any(not (isinstance(item, str)
                    or isinstance(item, re.Pattern) and isinstance(item.pattern, str))
               for item in alternatives):
            raise TypeError("text matchers must be strings or compiled string regexes")

        self._require_subscription_stream()
        received = asyncio.get_running_loop().create_future()

        def observe(incoming: _IncomingText) -> None:
            if received.done():
                return
            content = incoming.content(source, include_text_objects=include_text_objects)
            if content is not None and any(
                content == item if isinstance(item, str) else item.search(content)
                for item in alternatives
            ):
                unsubscribe()
                self._content_waits.discard(received)
                received.set_result(content)

        unsubscribe = PacketConnection._subscribe(self._text_observers, observe)
        self._content_waits.add(received)
        try:
            async with asyncio.timeout(timeout):
                return await received
        finally:
            unsubscribe()
            self._content_waits.discard(received)

    def add_pattern(self, name: str, pattern: ChatPatterns, *, repeat: bool = True) -> int:
        return self._add_pattern(self._patterns, name, pattern, repeat=repeat)

    def add_display_pattern(
        self, name: str, pattern: ChatPatterns, *, repeat: bool = True, locale: str | None = None,
        translations: TextTranslations | None = None,
    ) -> int:
        source = _display_text_source(locale, translations)
        self._require_subscription_stream()
        return self._add_pattern(self._display_patterns, name, pattern, repeat=repeat, text_source=source)

    def _add_pattern[T](
        self, registrations: dict[int, _RegisteredPattern[T]], name: str, pattern: ChatPatterns, *, repeat: bool,
        text_source: _DisplayTextSource = None,
    ) -> int:
        if isinstance(pattern, (str, re.Pattern)):
            pattern = (pattern,)
        elif not isinstance(pattern, Sequence):
            raise TypeError("expected a regex or an ordered sequence of regexes")
        patterns = tuple(re.compile(regex) for regex in pattern)
        if not patterns:
            raise ValueError("chat pattern sequence must not be empty")
        if any(not isinstance(regex.pattern, str) for regex in patterns):
            raise TypeError("chat patterns must match strings")
        pattern_id = next(self._pattern_ids)
        registrations[pattern_id] = _RegisteredPattern(name, patterns, repeat, text_source=text_source)
        return pattern_id

    def remove_pattern(self, name_or_id: str | int) -> int:
        return self._remove_pattern(self._patterns, name_or_id)

    def remove_display_pattern(self, name_or_id: str | int) -> int:
        return self._remove_pattern(self._display_patterns, name_or_id)

    @staticmethod
    def _remove_pattern[T](registrations: dict[int, _RegisteredPattern[T]], name_or_id: str | int) -> int:
        if isinstance(name_or_id, int):
            return int(registrations.pop(name_or_id, None) is not None)
        matching_ids = [pattern_id for pattern_id, pattern in registrations.items()
                        if pattern.name == name_or_id]
        for pattern_id in matching_ids:
            del registrations[pattern_id]
        return len(matching_ids)

    async def wait_for_match(self, name_or_id: str | int, *, timeout: float = 15) -> ChatMatch:
        self._require_pattern(self._patterns, name_or_id)
        return await self._wait_for_match(name_or_id, self._completed, timeout=timeout)

    async def wait_for_display_match(self, name_or_id: str | int, *, timeout: float = 15) -> DisplayMatch:
        self._require_subscription_stream()
        self._require_pattern(self._display_patterns, name_or_id)
        return await self._wait_for_match(name_or_id, self._display_completed, timeout=timeout, end_on_disconnect=True)

    async def _wait_for_match[M: (ChatMatch, DisplayMatch)](
        self, name_or_id: str | int, completions: list[M], *, timeout: float, end_on_disconnect: bool = False,
    ) -> M:
        received = None
        disconnect = self.packets.protocol.binding.DisconnectPacket.ID if end_on_disconnect else None

        def matches(raw: RawPacket) -> bool:
            nonlocal received
            if raw.packet_id == disconnect:
                raise ConnectionError("chat subscription stream closed while waiting for a display match")
            # The registered pattern observer runs before this packet waiter.
            for completed in completions:
                if name_or_id in (completed.pattern_id, completed.name):
                    received = completed
                    return True
            return False

        packet_ids = self._packet_ids if disconnect is None else (*self._packet_ids, disconnect)
        await self.packets.wait_for_packet(packet_ids, match=matches, timeout=timeout)
        assert received is not None
        return received

    def subscribe_message(
        self, callback: Callable[[ChatMessage], None], *, author: str | None = None,
    ) -> Callable[[], None]:
        self._require_subscription_stream()
        return self._subscribe(self._message_observers, callback, lambda event: author is None or event.author == author)

    def subscribe_text(
        self, callback: Callable[[TextEvent], None], *, kind: TextPacketType | None = None,
        author: str | None = None,
    ) -> Callable[[], None]:
        self._require_subscription_stream()

        def observe(incoming: _IncomingText) -> None:
            event = incoming.event
            if self._matches_text(event.kind, event.author, kind, author):
                callback(event)

        return PacketConnection._subscribe(self._text_observers, observe)

    def subscribe_match(
        self, name_or_id: str | int, callback: Callable[[ChatMatch], None],
    ) -> Callable[[], None]:
        self._require_subscription_stream()
        self._require_pattern(self._patterns, name_or_id)
        return self._subscribe(self._match_observers, callback,
                               lambda event: name_or_id in (event.pattern_id, event.name))

    def subscribe_display_match(
        self, name_or_id: str | int, callback: Callable[[DisplayMatch], None],
    ) -> Callable[[], None]:
        self._require_subscription_stream()
        self._require_pattern(self._display_patterns, name_or_id)
        return self._subscribe(self._display_match_observers, callback,
                               lambda event: name_or_id in (event.pattern_id, event.name))

    @staticmethod
    def _require_pattern[T](registrations: dict[int, _RegisteredPattern[T]], name_or_id: str | int) -> None:
        if isinstance(name_or_id, int):
            registered = name_or_id in registrations
        else:
            registered = any(pattern.name == name_or_id for pattern in registrations.values())
        if not registered:
            raise KeyError(name_or_id)

    def _require_subscription_stream(self) -> None:
        reader = self.packets._reader_task
        if self._subscriptions_closed or (reader is not None and reader.done()):
            raise ConnectionError("chat subscription stream is closed")

    @staticmethod
    def _subscribe[T](
        observers: list[Callable[[T], None]], callback: Callable[[T], None], matches: Callable[[T], bool],
    ) -> Callable[[], None]:
        def observe(event: T) -> None:
            if matches(event):
                callback(event)

        return PacketConnection._subscribe(observers, observe)

    def _end_subscriptions(self, _cause=None) -> None:
        self._subscriptions_closed = True
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
            self._unsubscribe_reader_end = None
        self._message_observers.clear()
        self._text_observers.clear()
        self._match_observers.clear()
        self._display_match_observers.clear()
        self._display_patterns.clear()
        self._display_completed.clear()
        for waiting in self._content_waits:
            if not waiting.done():
                waiting.set_exception(ConnectionError("chat subscription stream closed while waiting for text"))
        self._content_waits.clear()

    def close(self) -> None:
        self._end_subscriptions()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._patterns.clear()
        self._completed.clear()

    def project_text(self, raw: RawPacket) -> TextEvent | None:
        """Project one incoming text or managed chat packet for this session's observations."""
        packet = self.packets.protocol.decode(raw)
        if self._managed is not None and raw.packet_id == self._managed.ID:
            return self._project_managed(packet)
        body = getattr(packet, "body", packet)
        if body is packet:
            author = body.author if body.type in (
                TextPacketType.CHAT, TextPacketType.WHISPER, TextPacketType.ANNOUNCEMENT) else None
            params = tuple(body.params) if body.type in (
                TextPacketType.TRANSLATE, TextPacketType.POPUP, TextPacketType.JUKEBOX_POPUP) else None
        else:
            author = body.author if isinstance(body, self._text.AuthorAndMessage) else None
            params = tuple(body.params) if isinstance(body, self._text.MessageAndParams) else None
        return TextEvent(
            kind=body.type, message=body.message, localize=packet.localize, author=author, params=params,
            xuid=packet.xuid, platform_id=packet.platform_id, filtered_message=getattr(packet, "filtered_message", None),
        )

    def _project_managed(self, packet: ChatPacket) -> TextEvent | None:
        signed = packet.signed_chat
        signature_status = "unsigned"
        if signed.signature:
            if not signed.key_id:
                return None
            signature_status = "unverified"
            if self._managed_chat_verifier is not None:
                if self._managed_chat_verifier(packet.signed_chat) is not True:
                    return None
                signature_status = "verified"
        decorations = packet.formatting
        metadata = ManagedChatMetadata(
            signed.sender_id or None, packet.room_id, signed.message_id or None,
            signed.key_id or None, signature_status,
            getattr(decorations, "name_prefix", None), getattr(decorations, "name_postfix", None),
            getattr(decorations, "message_prefix", None), getattr(decorations, "message_postfix", None),
        )
        return TextEvent(
            TextPacketType.CHAT, signed.redacted_text or signed.scan_text,
            localize=False, author=signed.author_name or None, managed_chat=metadata,
        )

    def project_command_entry(self, entry: ChatMessage) -> ChatMessage | None:
        """Project a command output row for the chat display stream."""
        return entry

    def _clear_last_text(self) -> None:
        self._last_text = None

    def _read_text(self, raw: RawPacket) -> _IncomingText | None:
        cached = self._last_text
        if cached is not None and cached[0] is raw:
            incoming = cached[1]
        else:
            try:
                event = self.project_text(raw)
                if event is not None and not isinstance(event, TextEvent):
                    raise TypeError("project_text must return a TextEvent or None")
                incoming = None if event is None else _IncomingText(event, self._resource_pack_index)
            except (Exception, asyncio.CancelledError) as error:
                incoming = error
            # Raw waiters follow the session's subscription in the same synchronous dispatch.
            self._last_text = raw, incoming
            asyncio.get_running_loop().call_soon(self._clear_last_text)
        if isinstance(incoming, BaseException):
            raise incoming
        return incoming

    def _on_command_output(self, packet) -> None:
        if not self._message_observers:
            return
        for item in packet.output.messages:
            original = item.message_id
            params = tuple(item.params)
            template = None
            if self._translations is not None:
                try:
                    template = self._translations._template(original)
                except KeyError:
                    pass
            key, raw_message = original, None
            if template is not None:
                message = _format_native_translation(template, params)
            elif not _LOCALIZED_KEY_PREFIX.match(original) and any(character.isspace() for character in original):
                # Stock BDS sends preformatted text through the same field
                # as symbolic language keys.
                key, raw_message, message = None, original, original
            else:
                message = None
            if message is not None and not item.successful:
                message = "§c" + message
            entry = self.project_command_entry(
                ChatMessage(None, message, "command", key, params, raw_message, successful=item.successful),
            )
            if entry is not None:
                if not isinstance(entry, ChatMessage):
                    raise TypeError("project_command_entry must return a ChatMessage or None")
                self._notify(self._message_observers, entry)

    @staticmethod
    def _matches_text(
        text_kind: TextPacketType | int, source: str | None, kind: TextPacketType | None, author: str | None,
    ) -> bool:
        return ((kind is None or text_kind == kind)
                and (author is None or (source is not None and _author_without_reset(source) == author)))

    @staticmethod
    def _notify[T](observers: list[Callable[[T], None]], event: T) -> None:
        for callback in tuple(observers):
            try:
                callback(event)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "chat observer failed", "exception": error, "callback": callback,
                })

    def _on_packet(self, raw: RawPacket) -> None:
        binding = self.packets.protocol.binding
        if raw.packet_id == binding.DisconnectPacket.ID:
            self._end_subscriptions()
            return
        if raw.packet_id not in self._packet_ids:
            return
        # A repeated wire packet is a new dispatch, even when its body is identical.
        self._last_text = None
        self._completed.clear()
        self._display_completed.clear()
        if not (self._patterns or self._display_patterns or self._text_observers or self._message_observers):
            return
        incoming = self._read_text(raw)
        if incoming is None:
            return
        if self._patterns and (message := incoming.player_message()) is not None:
            self._advance_patterns(self._patterns, self._completed, message, lambda _: message.message, ChatMatch)
        if self._display_patterns or self._text_observers or self._message_observers:
            self._advance_patterns(
                self._display_patterns, self._display_completed, incoming.event, incoming.content, DisplayMatch,
            )
            self._notify(self._text_observers, incoming)
            if self._message_observers and (entry := incoming.chat_message(self._translations)) is not None:
                self._notify(self._message_observers, entry)
        for completed in self._completed:
            self._notify(self._match_observers, completed)
        for completed in self._display_completed:
            self._notify(self._display_match_observers, completed)

    @staticmethod
    def _advance_patterns[T, M](
        registrations: dict[int, _RegisteredPattern[T]], completions: list[M], event: T,
        content_for: Callable[[_DisplayTextSource], str | None],
        make_match: Callable[[int, str, tuple[T, ...], tuple[re.Match[str], ...]], M],
    ) -> None:
        for pattern_id, pattern in tuple(registrations.items()):
            content = content_for(pattern.text_source)
            if content is None:
                continue
            match = pattern.patterns[len(pattern.matches)].search(content)
            if match is None:
                continue
            pattern.events.append(event)
            pattern.matches.append(match)
            if len(pattern.matches) == len(pattern.patterns):
                completions.append(make_match(
                    pattern_id, pattern.name, tuple(pattern.events), tuple(pattern.matches),
                ))
                if pattern.repeat:
                    pattern.events.clear()
                    pattern.matches.clear()
                else:
                    del registrations[pattern_id]


class IncomingChatFactory(Protocol):
    """Build a fresh incoming chat handler for a Client connection."""

    def __call__(
        self, packets: PacketConnection, /, *, resource_pack_index: ResourcePackIndex | None,
        translations: TextTranslations | None,
    ) -> IncomingChat: ...


class _ChatSender:
    def __init__(
        self, packets, name: str, *, _xuid: str = "", managed_chat_enabled: bool = False,
        managed_chat_signer: ManagedChatSigner | None = None,
    ):
        self.packets = packets
        self.name = name
        self._xuid = _xuid
        self.managed_chat_enabled = managed_chat_enabled
        self._managed_chat_signer = managed_chat_signer

    async def send(self, message: str) -> None:
        """Send a chat packet; this does not confirm BDS relayed it."""
        if self.managed_chat_enabled:
            if not self._xuid or self._managed_chat_signer is None:
                raise ManagedChatUnavailable(
                    "managed chat requires Xbox login and an authorized Mojang Chat Service signer",
                )
            chat = self.packets.protocol.binding.packets[ChatPacket.ID]
            signed = await self._managed_chat_signer(message, xuid=self._xuid)
            if (not isinstance(signed, chat.SignedChat) or signed.scan_text != message
                    or not all((signed.key_id, signed.sender_id, signed.message_id, signed.signature))):
                raise ManagedChatUnavailable("the managed chat signer did not return a complete envelope for this message")
            await self.packets.send(chat(signed_chat=signed))
            return
        text = self.packets.protocol.binding.TextPacket
        fields = dict(type=TextPacketType.CHAT, author=self.name, message=message)
        if hasattr(text, "AuthorAndMessage"):
            fields = dict(body=text.AuthorAndMessage(**fields), filtered_message=None)
        packet = text(localize=False, xuid=self._xuid, platform_id="", **fields)
        await self.packets.send(packet)

    async def send_whisper(
        self, recipient: str, message: str, *, player_uuid: UUID, player_unique_id: int,
    ) -> None:
        if self.managed_chat_enabled:
            raise ManagedChatUnavailable("private chat is not supported in a managed chat session")
        if (
            not recipient.strip(" \t") or any(char in recipient for char in _COMMAND_BREAKS)
            or _RECIPIENT_SELECTOR.match(recipient.lstrip(" \t"))
        ):
            raise ValueError("whisper recipient must be a literal player name")
        if not message.strip(" ") or any(char in message for char in _COMMAND_BREAKS):
            raise ValueError("whisper text must be a nonempty line")
        if _contains_message_selector(message):
            raise ValueError("whisper text contains an unquoted Bedrock selector")

        target = json.dumps(recipient, ensure_ascii=False)
        await self.packets.send(_command_request(
            self.packets.protocol.binding, f"/tell {target} {message}", player_uuid, player_unique_id,
        ))


class Chat(IncomingChat, _ChatSender):
    def __init__(
        self, packets, name: str, *, resource_pack_index: ResourcePackIndex | None = None,
        translations: TextTranslations | None = None, _xuid: str = "",
    ):
        IncomingChat.__init__(self, packets, resource_pack_index=resource_pack_index, translations=translations)
        _ChatSender.__init__(self, packets, name, _xuid=_xuid)
        self._start()
