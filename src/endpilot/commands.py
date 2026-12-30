"""Published commands, player command feedback and command block edits."""

import asyncio
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite
import re
import secrets
from typing import Literal
import uuid

from bedrock_protocol import CommandBlockMode, DecodeError, TextPacketType, nbt

from .blocks import Blocks, BlockEntityUpdate, BlockStateObservation
from .protocol import RawPacket


_DISCONNECT_ERROR = "server disconnected while waiting for command feedback"
_OUTPUT_TIMEOUT_ERROR = "command output timed out"
_COMMAND_ORIGIN_SEQUENCE_MASK = (1 << 62) - 1
_COMMAND_ORIGIN_VARIANT = 2 << 62
_EDIT_DISCONNECT_ERROR = "connection ended during command block edit"
_EDIT_DIMENSION_ERROR = "dimension changed during command block edit"
_COMMAND_BLOCK_TYPES = {
    "impulse": ("minecraft:command_block", CommandBlockMode.NORMAL),
    "repeating": ("minecraft:repeating_command_block", CommandBlockMode.REPEATING),
    "chain": ("minecraft:chain_command_block", CommandBlockMode.CHAIN),
}
_COMMAND_BLOCK_MODES = dict(_COMMAND_BLOCK_TYPES.values())
_LITERAL_PLAYER_NAME = re.compile(r"[A-Za-z0-9_]+(?: +[A-Za-z0-9_]+)*")
_PLAYER_NAME_ESCAPE = re.compile(r'\\(["\\])')
_QUOTED_PLAYER = re.compile(r'"((?:[^"\\\r\n]|\\["\\])*)("|\\?\Z)')
_COMMAND_WORD = re.compile(r"\S+")
_TICKING_AREA_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_STRUCTURE_NAME = re.compile(r"(?:[a-z0-9_.-]+:)?[a-z0-9_.-]+")
_FUNCTION_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
_JIGSAW_POOL = re.compile(r"(?:[A-Za-z0-9_.-]+:)?" + _FUNCTION_PATH.pattern)
_RESOURCE_ID = re.compile(r"(?:[A-Za-z0-9_.-]+:)?[A-Za-z0-9_.-]+")
_CLOCK_MARKER = re.compile(r"[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)*")
_SELECTION_SYMBOL = 0x00100008
_WILDCARD_SELECTION_SYMBOL = 0x0010000A
_TARGET_SYMBOLS = (_SELECTION_SYMBOL, _WILDCARD_SELECTION_SYMBOL)
_INTEGER_SYMBOL = 0x00100001
_VAL_SYMBOL = 0x00100003
_RVAL_SYMBOL = 0x00100004
_FILE_PATH_SYMBOL = 0x00100011
_SCOREBOARD_OPERATOR_SYMBOL = 0x00100006
_SCORE_COMPARISON_SYMBOL = 0x00100007
_SCORE_RANGE_SYMBOL = 0x00100017
_SCOREBOARD_OPERATOR = re.compile(r"[+*/%\-]=|><|[=<>]")
_SCORE_COMPARISON = re.compile(r"[<>]=?|=")
_SCORE_RANGE_SEPARATOR = re.compile(r"[ \t]*\.\.")
_STRING_SYMBOL = 0x00100038
_CLOCK_MARKER_SYMBOL = 0x00100056
_INTEGER_ARGUMENT = re.compile(r"-?[0-9]+")
_DECIMAL_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
# Binary32 rounding midpoints at zero (2**-150) and at overflow.
_FLOAT32_ZERO_MIDPOINT = Decimal(f"{5 ** 150}e-150")
_FLOAT32_OVERFLOW_MIDPOINT = Decimal((1 << 128) - (1 << 103))
_BARE_ENTITY_SELECTORS = frozenset(("@s", "@p", "@r", "@a", "@e"))
_ENTITY_SELECTOR_FILTER = re.compile(
    r" *(?:type *= *([a-z0-9_.-]+(?::[a-z0-9_./-]+)?)"
    # For an empty tag, the spaces after "=" must not compete with those before the delimiter.
    r'|tag *= *+(?:"[A-Za-z0-9_]+"|!?[A-Za-z0-9_]*)|c *= *([+-]?0*1)) *([,\]])'
)
_POSITION_SYMBOLS = (0x00100040, 0x00100041)
_COORDINATE_EXPONENT = re.compile(r"[eE][+-]?[0-9]")
_BLOCK_STATES_SYMBOL = 0x00100054
_BLOCK_STATE_STRING = r'"(?:[^"\\\r\n]|\\["\\])*"'
_EMPTY_BLOCK_STATES = re.compile(r"[ \t]*\]")
_BLOCK_STATE_FIELD = re.compile(
    rf"[ \t]*{_BLOCK_STATE_STRING}[ \t]*=[ \t]*"
    rf"(?:{_BLOCK_STATE_STRING}|(?ai:true|false)|([+-]?[0-9]+))[ \t]*([,\]])"
)


@dataclass(frozen=True, slots=True)
class CommandCatalogEntry:
    """A published name and the aliases referenced by its advertisement."""

    name: str
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CommandCatalog:
    """An independent snapshot of one server command advertisement."""

    commands: tuple[CommandCatalogEntry, ...]


@dataclass(frozen=True, slots=True)
class CommandCompletion:
    """Candidate tokens and the half-open Python string span they replace."""

    start: int
    end: int
    tokens: tuple[str, ...]


# A parameter refers to an enum, target, number, position, or block states. None also
# accepts a plain literal name where the existing positional grammar supports one.
type _EnumRef = tuple[str, ...] | int


@dataclass(frozen=True, slots=True)
class _LootTools:
    index: int


type _CompletionRef = _EnumRef | _LootTools | Literal[
    "@s", "self-or-player", "selection", "execute-target", "integer", "decimal", "position", "relative-pair",
    "block-states", "tickingarea-name", "structure-name", "single-entity-target", "axis-set",
    "preload-name", "function-path", "duration-t", "duration-s", "duration-d", "xp-levels",
    "clock-marker", "resource-id", "loot-table", "jigsaw-pool",
    "scoreboard-operator", "score-comparison", "score-range",
] | None
type _CompletionPrefix = tuple[_CompletionRef, ...]
type _WordPosition = tuple[int, int]


@dataclass(frozen=True, slots=True)
class _ChainedOverload:
    parameters: _CompletionPrefix
    continuation: int | Literal["command"] | None


type _ChainedGroups = dict[int, tuple[_ChainedOverload, ...]]


@dataclass(slots=True)
class _CommandAdvertisement:
    catalog: CommandCatalog
    overloads: dict[str, tuple[_CompletionPrefix, ...]]
    soft_enums: list[tuple[str, tuple[str, ...]]]
    player_target_commands: set[str]
    scoreboard_player_overloads: dict[str, list[tuple[_CompletionPrefix, bool]]]
    chained_overloads: dict[str, list[_ChainedGroups]]
    unique_command_names: set[str]
    entity_selector_types: frozenset[str]

    def enum_values(self, ref: _CompletionRef) -> tuple[str, ...]:
        if isinstance(ref, int):
            return self.soft_enums[ref][1]
        if isinstance(ref, _LootTools):
            # A table has no entity hands, even though the shared Tool enum lists them.
            return tuple(value for value in self.soft_enums[ref.index][1] if value not in ("mainhand", "offhand"))
        return ref if isinstance(ref, tuple) else ()

    def matches_argument(
        self, ref: _CompletionRef, argument: str, *, player_names: Collection[str] | None = None,
    ) -> bool:
        if ref is None:
            return argument == "@s" or all(character.isalnum() or character == "_" for character in argument)
        if ref == "@s":
            return argument == "@s"
        if ref == "self-or-player":
            return argument == "@s" or (
                player_names is not None and argument in player_names and _literal_player_token(argument) == argument
            )
        if ref == "integer":
            return _matches_integer_argument(argument)
        if ref == "decimal":
            return _matches_decimal_argument(argument)
        if ref == "tickingarea-name":
            return _TICKING_AREA_NAME.fullmatch(argument) is not None
        if ref == "structure-name":
            return _STRUCTURE_NAME.fullmatch(argument) is not None
        if ref in ("preload-name", "function-path", "clock-marker", "resource-id", "loot-table", "axis-set", "jigsaw-pool"):
            quoted = len(argument) >= 2 and argument[0] == argument[-1] == '"'
            if quoted:
                argument = argument[1:-1]
            if ref == "axis-set":
                axes = set(argument)
                return 1 <= len(argument) <= 3 and len(axes) == len(argument) and axes <= {"x", "y", "z"}
            if ref == "clock-marker":
                return _CLOCK_MARKER.fullmatch(argument) is not None and (
                    quoted or _INTEGER_ARGUMENT.fullmatch(argument) is None
                )
            if ref == "resource-id":
                return _RESOURCE_ID.fullmatch(argument) is not None
            if ref == "preload-name":
                return _TICKING_AREA_NAME.fullmatch(argument) is not None
            if ref == "jigsaw-pool":
                return _JIGSAW_POOL.fullmatch(argument) is not None
            if ref == "loot-table" and not quoted and "/" in argument:
                return False
            return _FUNCTION_PATH.fullmatch(argument) is not None
        if ref in ("duration-t", "duration-s", "duration-d"):
            return argument.endswith(ref[-1]) and _matches_integer_argument(argument[:-1])
        if ref == "xp-levels":
            return argument.endswith(("l", "L")) and _matches_integer_argument(argument[:-1])
        return argument in self.enum_values(ref)

    def complete_parameters(
        self, parameters: _CompletionPrefix, words: list[str], spans: list[re.Match[str]], start: _WordPosition, prefix: str,
        prefix_start: int, matches: dict[int, list[str]], player_names: Collection[str] | None,
    ) -> _WordPosition | None:
        position, offset = start
        end = len(words)
        for index, ref in enumerate(parameters):
            if ref == "position":
                consumed = _consume_position(words, prefix, position, offset)
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            if ref == "relative-pair":
                consumed = _consume_relative_pair(spans, position, offset, end)
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            if ref in ("selection", "execute-target", "single-entity-target"):
                consumed = _complete_target(
                    spans, position, offset, end, player_names, matches,
                    entity_types=self.entity_selector_types if ref != "selection" else None,
                    single_entity=ref == "single-entity-target",
                )
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            if ref == "block-states":
                consumed = _consume_block_states(spans, position, offset, end)
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            if ref == "score-range":
                consumed = _consume_score_range(spans, position, offset, end)
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            argument = (prefix if position == end else words[position])[offset:]
            if ref in ("scoreboard-operator", "score-comparison"):
                pattern = _SCOREBOARD_OPERATOR if ref == "scoreboard-operator" else _SCORE_COMPARISON
                operator = pattern.match(argument)
                if operator is None:
                    return None
                closing = spans[position].start() + offset + operator.end()
                consumed = _word_position_after(spans, position, end, closing, allow_remainder=True)
                if consumed is None:
                    return None
                position, offset = consumed
                continue
            if index + 1 < len(parameters) and parameters[index + 1] == "block-states":
                # An opening bracket can delimit the advertised block name without whitespace.
                bracket = argument.find("[")
                if bracket >= 0:
                    if not self.matches_argument(ref, argument[:bracket]):
                        return None
                    offset += bracket
                    continue
            if position == end:
                candidates = [value for value in self.enum_values(ref) if value.startswith(argument)]
                if candidates:
                    matches.setdefault(prefix_start + offset, []).extend(candidates)
                return None
            if not self.matches_argument(ref, argument, player_names=player_names):
                return None
            position += 1
            offset = 0
        return position, offset

    def complete_chained(
        self, name: str, words: list[str], spans: list[re.Match[str]], first_argument: _WordPosition, prefix: str,
        prefix_start: int, matches: dict[int, list[str]], player_names: Collection[str] | None,
    ) -> set[_WordPosition]:
        end = len(words)
        embedded = set()
        for groups in self.chained_overloads.get(name, ()):
            pending = [(first_argument, overload) for group in reversed(groups) for overload in reversed(groups[group])]
            reached = {(first_argument, group) for group in groups}
            while pending:
                start, overload = pending.pop()
                position = self.complete_parameters(
                    overload.parameters, words, spans, start, prefix, prefix_start, matches, player_names,
                )
                if position is None:
                    continue
                continuation = overload.continuation
                if isinstance(continuation, int):
                    state = (position, continuation)
                    if state not in reached and continuation in groups:
                        reached.add(state)
                        pending.extend((position, branch) for branch in reversed(groups[continuation]))
                elif continuation == "command":
                    index, offset = position
                    if index == end and position not in embedded and not prefix.startswith("/", offset):
                        names = _command_names(self.catalog, prefix[offset:])
                        if names:
                            matches.setdefault(prefix_start + offset, []).extend(names)
                    embedded.add(position)
        return embedded

    def complete_quoted_scoreboard_target(
        self, name: str, text: str, category: str, action: str, target_start: int, player_names: Iterable[str],
    ) -> CommandCompletion | None:
        overloads = self.scoreboard_player_overloads.get(name)
        if not overloads:
            return None
        if category != "players" or action not in ("set", "reset", "add", "remove") or text[target_start] != '"':
            return None
        requires_numeric_overload = action in ("add", "remove")
        matched = [
            overload for overload, numeric_overload in overloads
            if (not requires_numeric_overload or numeric_overload)
            and self.matches_argument(overload[0], category) and self.matches_argument(overload[1], action)
        ]
        if not matched:
            return None

        end = len(text)
        literal_start = target_start + 1
        closing_quote = text.find('"', literal_start)
        if closing_quote < 0:
            names = _player_tokens(text[literal_start:], player_names)
            return CommandCompletion(target_start, end, tuple(dict.fromkeys(names)))
        after_quote = closing_quote + 1
        if after_quote == end or not text[after_quote].isspace():
            return None
        prefix = text[after_quote:].lstrip()
        if any(character.isspace() for character in prefix):
            return None
        values = ()
        literal = text[literal_start:closing_quote]
        if _LITERAL_PLAYER_NAME.fullmatch(literal) and literal in player_names:
            values = tuple(dict.fromkeys(
                value for overload in matched if len(overload) > 3 and (ref := overload[3]) is not None
                for value in self.enum_values(ref) if value.startswith(prefix)
            ))
        return CommandCompletion(end - len(prefix), end, values)

    def complete_arguments(
        self, name: str, text: str, spans: list[re.Match[str]], words: list[str], command_at: _WordPosition,
        prefix: str, player_names: Collection[str],
    ) -> tuple[CommandCompletion, set[_WordPosition]]:
        end = len(text)
        command_word, _ = command_at
        first = command_word + 1
        count = len(words) - first
        if count >= 2 and first + 2 < len(spans):
            quoted = self.complete_quoted_scoreboard_target(
                name, text, words[first], words[first + 1], spans[first + 2].start(), player_names,
            )
            if quoted is not None:
                return quoted, set()

        start = end - len(prefix)
        matches: dict[int, list[str]] = {}
        target_names = player_names if name in self.unique_command_names else None
        for overload in self.overloads.get(name, ()):
            self.complete_parameters(overload, words, spans, (first, 0), prefix, start, matches, target_names)
        if name in self.player_target_commands:
            target_start = spans[command_word].end()
            while target_start < end and text[target_start] in " \t":
                target_start += 1
            if text.startswith('"', target_start) and text.find('"', target_start + 1) < 0:
                if not matches or target_start == next(iter(matches)):
                    names = _player_tokens(text[target_start + 1:], player_names)
                    matches.setdefault(target_start, []).extend(names)
                    if target_start != start:
                        return CommandCompletion(target_start, end, tuple(dict.fromkeys(matches[target_start]))), set()
            elif count == 0 and target_start == start:
                names = tuple(_player_tokens(prefix, player_names))
                if names:
                    matches.setdefault(start, []).extend(names)
        embedded = self.complete_chained(name, words, spans, (first, 0), prefix, start, matches, target_names)
        start = next(iter(matches), start)
        return CommandCompletion(start, end, tuple(dict.fromkeys(matches.get(start, ())))), embedded

    def update_soft_enum(self, packet, update_type) -> None:
        name, operation = packet.enum_name, packet.type
        values = packet.values
        for index, (enum_name, current) in enumerate(self.soft_enums):
            if enum_name != name:
                continue
            if operation == update_type.ADD:
                updated = tuple(dict.fromkeys((*current, *values)))
            elif operation == update_type.REMOVE:
                removed = set(values)
                updated = tuple(value for value in current if value not in removed)
            elif operation == update_type.REPLACE:
                updated = tuple(dict.fromkeys(values))
            else:
                return
            self.soft_enums[index] = (name, updated)


def _parameter_ref(symbol: int, hard_enums: tuple[tuple[str, ...], ...], soft_enum_count: int) -> _CompletionRef:
    if symbol == _INTEGER_SYMBOL:
        return "integer"
    if symbol == _VAL_SYMBOL:
        return "decimal"
    if symbol in _TARGET_SYMBOLS:
        return "@s"
    if symbol in _POSITION_SYMBOLS:
        return "position"
    # Command registry enum symbols use the low 20 bits for the index.
    kind, index = symbol & 0xFFF00000, symbol & 0xFFFFF
    if kind == 0x00300000 and index < len(hard_enums):
        return hard_enums[index]
    if kind == 0x04100000 and index < soft_enum_count:
        return index
    return None


def _matches_integer_argument(argument: str) -> bool:
    if _INTEGER_ARGUMENT.fullmatch(argument) is None:
        return False
    # Compare the significant digits to the signed 32-bit limit without converting a long input.
    digits = argument.removeprefix("-").lstrip("0")
    limit = "2147483648" if argument.startswith("-") else "2147483647"
    return len(digits) < len(limit) or (len(digits) == len(limit) and digits <= limit)


def _advertised_postfix(packet, symbol: int) -> str | None:
    kind, index = symbol & 0xFFF00000, symbol & 0xFFFFF
    if kind == 0x01000000 and index < len(packet.postfixes):
        return packet.postfixes[index]
    return None


def _named_hard_enum(packet, symbol: int, hard_enums, name: str) -> tuple[str, ...] | None:
    ref = _parameter_ref(symbol, hard_enums, 0)
    if isinstance(ref, tuple) and packet.enums[symbol & 0xFFFFF].name == name:
        return ref
    return None


def _matches_decimal_argument(argument: str, *, allow_leading_dot: bool = False) -> bool:
    if (not allow_leading_dot and argument.startswith(".")) or _DECIMAL_NUMBER.fullmatch(argument) is None:
        return False
    magnitude = Decimal(argument).copy_abs()
    return magnitude.is_zero() or _FLOAT32_ZERO_MIDPOINT < magnitude < _FLOAT32_OVERFLOW_MIDPOINT


def _complete_target(
    spans: list[re.Match[str]], position: int, offset: int, end: int, names: Collection[str] | None,
    matches: dict[int, list[str]], *, entity_types: frozenset[str] | None, single_entity: bool = False,
) -> _WordPosition | None:
    text = spans[0].string
    start = spans[position].start() + offset if position < len(spans) else len(text)
    if text.startswith("@", start):
        if single_entity and not text.startswith("@e", start):
            entity_types, single_entity = None, False
        return _consume_entity_selector(spans, position, offset, end, entity_types, single_entity=single_entity)
    if names is None:
        return None
    if text.startswith('"', start):
        quoted = _QUOTED_PLAYER.match(text, start)
        if quoted is None:
            return None
        if quoted[2] != '"':
            matches.setdefault(start, []).extend(_player_tokens(text[start:], names, escapes=True))
        elif quoted.end() < len(text) and text[quoted.end()].isspace():
            name = _PLAYER_NAME_ESCAPE.sub(r"\1", quoted[1])
            if name.isprintable() and name in names:
                return _word_position_after(spans, position, end, quoted.end())
        return None
    if position == end:
        tokens = tuple(_player_tokens(text[start:], names, escapes=True))
        if tokens:
            matches.setdefault(start, []).extend(tokens)
        return None
    name = spans[position].group()[offset:]
    return (position + 1, 0) if name in names and _literal_player_token(name) == name else None


def _consume_entity_selector(
    spans: list[re.Match[str]], position: int, offset: int, end: int, entity_types: frozenset[str] | None,
    *, single_entity: bool,
) -> _WordPosition | None:
    ordinary_selection = entity_types is None or single_entity
    if position == end and not ordinary_selection:
        return None
    first = spans[position]
    target = first.group()[offset:]
    selector = target[:2]
    # Only the native execute branches have established support for @e and type filters.
    if selector not in _BARE_ENTITY_SELECTORS or (selector == "@e" and entity_types is None):
        return None
    if len(target) == 2:
        return (position + 1, 0) if position < end and not single_entity else None
    if target[2] != "[":
        return None
    filter_end = first.start() + offset + 3
    limit = spans[-1].end() if ordinary_selection else spans[end - 1].end()
    seen_type = False
    seen_count = False
    while (field := _ENTITY_SELECTOR_FILTER.match(first.string, filter_end, limit)) is not None:
        entity_type, count, separator = field.groups()
        if entity_type is not None:
            # Bedrock rejects type filters on @p and @a, even for the player type.
            if entity_types is None or seen_type or selector in ("@p", "@a") or entity_type not in entity_types:
                return None
            seen_type = True
        if count is not None:
            if not single_entity or seen_count:
                return None
            seen_count = True
        filter_end = field.end()
        if separator == "]":
            break
    else:
        return None
    if single_entity and not seen_count:
        return None
    # An ordinary selection's closing bracket can delimit the next argument inside a word.
    return _word_position_after(spans, position, end, filter_end, allow_remainder=ordinary_selection)


def _word_position_after(
    spans: list[re.Match[str]], position: int, end: int, closing: int, *, allow_remainder: bool = False,
) -> _WordPosition | None:
    limit = min(end + 1, len(spans)) if allow_remainder else end
    for index in range(position, limit):
        word = spans[index]
        if closing == word.end():
            return (index + 1, 0) if index < end else None
        if closing < word.end():
            return (index, closing - word.start()) if allow_remainder else None
    return None


def _consume_block_states(
    spans: list[re.Match[str]], position: int, offset: int, end: int,
) -> _WordPosition | None:
    if position >= len(spans):
        return None
    word = spans[position]
    start = word.start() + offset
    text = word.string
    if not text.startswith("[", start):
        return None
    field_start = start + 1
    if (empty := _EMPTY_BLOCK_STATES.match(text, field_start)) is not None:
        return _word_position_after(spans, position, end, empty.end(), allow_remainder=True)
    while (field := _BLOCK_STATE_FIELD.match(text, field_start)) is not None:
        integer, separator = field.groups()
        if integer is not None and not _matches_integer_argument(integer.removeprefix("+")):
            return None
        if separator == "]":
            return _word_position_after(spans, position, end, field.end(), allow_remainder=True)
        field_start = field.end()
    return None


def _consume_position(words: list[str], prefix: str, position: int, offset: int) -> _WordPosition | None:
    end = len(words)
    word = words[position] if position < end else prefix
    if offset == len(word):
        return None
    local = word[offset] == "^"
    for axis in range(3):
        if offset == len(word):
            if position == end:
                return None
            position += 1
            offset = 0
            word = words[position] if position < end else prefix
            if not word:
                return None
        marker = word[offset]
        marked = marker in "~^"
        if (marker == "^") != local or marker == ".":
            return None
        if marked:
            offset += 1
        number = _DECIMAL_NUMBER.match(word, offset)
        if number is not None:
            offset = number.end()
        elif not marked or (offset < len(word) and word[offset] in "+-.0123456789"):
            return None
        if offset < len(word):
            following = word[offset]
            if _COORDINATE_EXPONENT.match(word, offset):
                return None
            if axis < 2 and following not in "~^":
                return None
            if axis == 2 and following not in "~^" and (not marked or following in '+-.0123456789"\''):
                return None
    if offset < len(word):
        return position, offset
    if position < end:
        return position + 1, 0
    return None  # The final axis is still the active word.


def _consume_score_range(spans: list[re.Match[str]], position: int, offset: int, end: int) -> _WordPosition | None:
    if position >= len(spans):
        return None
    word = spans[position]
    text = word.string
    start = word.start() + offset
    lower = _INTEGER_ARGUMENT.match(text, start)
    if lower is not None and not _matches_integer_argument(lower[0]):
        return None
    lower_end = start if lower is None else lower.end()
    separator = _SCORE_RANGE_SEPARATOR.match(text, lower_end)
    if separator is None:
        return _word_position_after(spans, position, end, lower_end) if lower is not None else None

    upper_start = separator.end()
    while upper_start < len(text) and text[upper_start] in " \t":
        upper_start += 1
    upper = _INTEGER_ARGUMENT.match(text, upper_start)
    if upper is not None:
        if not _matches_integer_argument(upper[0]):
            return None
        return _word_position_after(spans, position, end, upper.end())
    if lower is None:
        return None
    # Only an open upper end lets the next chain word start immediately after the dots.
    return _word_position_after(spans, position, end, separator.end(), allow_remainder=True)


def _consume_relative_pair(spans: list[re.Match[str]], position: int, offset: int, end: int) -> _WordPosition | None:
    for axis in range(2):
        if position >= len(spans):
            return None
        word = spans[position]
        text = word.string
        start = word.start() + offset
        relative = text.startswith("~", start)
        number_start = start + 1 if relative else start
        number = _DECIMAL_NUMBER.match(text, number_start, word.end())
        if number is None:
            if not relative:
                return None
            closing = number_start
        else:
            if not _matches_decimal_argument(number[0], allow_leading_dot=relative):
                return None
            closing = number.end()
        if closing < word.end():
            following = text[closing]
            if axis == 0:
                if following != "~":
                    return None
            elif (
                not relative or not following.isascii() or not following.isalpha()
                or _COORDINATE_EXPONENT.match(text, closing, word.end())
            ):
                return None
        consumed = _word_position_after(spans, position, end, closing, allow_remainder=True)
        if consumed is None:
            return None
        position, offset = consumed
    return position, offset


def _is_scoreboard_objective(packet, ref: _CompletionRef) -> bool:
    return isinstance(ref, int) and packet.soft_enums[ref].name == "ScoreboardObjectives"


def _camera_rotation_tail(packet, params, index: int, prefix, hard_enums) -> _CompletionPrefix | None:
    # Ordinary prefix parsing has already validated every preceding parameter type.
    preset = prefix[2]
    if (
        any(param.optional for param in params)
        or prefix[:2] != ["selection", ("set",)] or prefix[-1] != ("rot",)
        or not isinstance(preset, int) or packet.soft_enums[preset].name != "CameraPresets"
        or tuple(param.name for param in params[:3]) != ("players", "set", "preset")
        or tuple(param.name for param in params[index - 1:index + 2]) != ("rot", "xRot", "yRot")
        or params[index + 1].parse_symbol != _RVAL_SYMBOL
    ):
        return None
    tail = tuple(_parameter_ref(param.parse_symbol, hard_enums, len(packet.soft_enums)) for param in params[index + 2:])
    view = (("view_offset",), "decimal", "decimal")
    entity = (("entity_offset",), "decimal", "decimal", "decimal")
    return tail if tail in (view, entity, view + entity) else None


def _teleport_rotation_prefix(packet, params, hard_enums) -> _CompletionPrefix | None:
    if len(params) not in (5, 6):
        return None
    symbol = params[-1].parse_symbol
    boolean = _parameter_ref(symbol, hard_enums, 0)
    if boolean != ("true", "false") or packet.enums[symbol & 0xFFFFF].name != "Boolean":
        return None
    signature = tuple((param.name, param.parse_symbol, param.optional) for param in params)
    rotated = (
        ("destination", _POSITION_SYMBOLS[1], False),
        ("yRot", _RVAL_SYMBOL, True), ("xRot", _RVAL_SYMBOL, True),
        ("checkForBlocks", symbol, True), ("forceProvidedPositionOnDimensionChange", symbol, True),
    )
    prefix: _CompletionPrefix = ("position", "relative-pair", boolean, boolean)
    if signature == rotated:
        return prefix
    if signature == (("victim", _SELECTION_SYMBOL, False), *rotated):
        return ("selection", *prefix)
    return None


def _summon_rotation_prefix(packet, params, hard_enums) -> _CompletionPrefix | None:
    if len(params) != 6:
        return None
    entity_symbol = params[0].parse_symbol
    event_symbol = params[4].parse_symbol
    entity_types = _parameter_ref(entity_symbol, hard_enums, 0)
    event = _parameter_ref(event_symbol, hard_enums, len(packet.soft_enums))
    if (
        not isinstance(entity_types, tuple) or packet.enums[entity_symbol & 0xFFFFF].name != "EntityType"
        or not isinstance(event, int) or packet.soft_enums[event].name != "EntityEvents"
        or tuple((param.name, param.parse_symbol, param.optional) for param in params) != (
            ("entityType", entity_symbol, False), ("spawnPos", _POSITION_SYMBOLS[1], True),
            ("yRot", _RVAL_SYMBOL, True), ("xRot", _RVAL_SYMBOL, True),
            ("spawnEvent", event_symbol, True), ("nameTag", _STRING_SYMBOL, True),
        )
    ):
        return None
    return (entity_types, "position", "relative-pair", event)


def _is_structure_name(packet, params, index: int, hard_enums, prefix) -> bool:
    if index != 1 or len(params) < 4 or params[0].name != "action" or params[0].optional:
        return False
    action = params[0].parse_symbol
    if prefix not in ([("load",)], [("save",)]):
        return False
    if (prefix[0], packet.enums[action & 0xFFFFF].name) not in (
        (("load",), "StructureLoadAction"), (("save",), "StructureSaveAction"),
    ):
        return False
    for following in range(2, len(params)):
        param = params[following]
        if param.parse_symbol == _POSITION_SYMBOLS[0] and not param.optional:
            continue
        return following > 2 and isinstance(_parameter_ref(param.parse_symbol, hard_enums, 0), tuple)
    return False


def _is_single_entity_before_collision_flags(packet, params, index: int, hard_enums, prefix) -> bool:
    target = params[index]
    if target.optional or len(params) != index + 3:
        return False
    if target.name == "destination":
        if prefix != ["selection"] or params[0].name != "victim" or params[0].optional:
            return False
    elif target.name == "lookAtEntity":
        if prefix not in (["position", ("facing",)], ["selection", "position", ("facing",)]):
            return False
        position, facing = params[index - 2:index]
        if (
            (position.name, position.parse_symbol, position.optional) != ("destination", _POSITION_SYMBOLS[1], False)
            or facing.name != "facing" or facing.optional
            or packet.enums[facing.parse_symbol & 0xFFFFF].name != "TeleportFacing"
            or (index == 3 and (params[0].name != "victim" or params[0].optional))
        ):
            return False
    else:
        return False
    check, force = params[index + 1:]
    symbol = check.parse_symbol
    return (
        check.name == "checkForBlocks" and check.optional
        and force.name == "forceProvidedPositionOnDimensionChange" and force.optional and force.parse_symbol == symbol
        and _parameter_ref(symbol, hard_enums, 0) == ("true", "false")
        and packet.enums[symbol & 0xFFFFF].name == "Boolean"
    )


def _schedule_delay_prefix(packet, params, hard_enums) -> _CompletionPrefix | None:
    if len(params) != 5:
        return None
    mode, action, function, duration, delay_mode = params
    if (
        [param.name for param in params] != ["mode", "condition", "function", "time", "DelayMode"]
        or any(param.optional for param in params[:-1]) or not delay_mode.optional
        or function.parse_symbol != _FILE_PATH_SYMBOL
        or _parameter_ref(mode.parse_symbol, hard_enums, 0) != ("delay",)
        or _parameter_ref(action.parse_symbol, hard_enums, 0) != ("add",)
    ):
        return None
    modes = _named_hard_enum(packet, delay_mode.parse_symbol, hard_enums, "DelayMode")
    if modes is None:
        return None
    if duration.parse_symbol == _INTEGER_SYMBOL:
        return (("delay",), ("add",), "function-path", "integer", modes)
    suffix = _advertised_postfix(packet, duration.parse_symbol)
    if suffix in ("t", "s", "d"):
        return (("delay",), ("add",), "function-path", f"duration-{suffix}", modes)
    return None


def _clock_marker_prefix(packet, params, hard_enums, prefix) -> bool:
    if len(params) not in (3, 5):
        return False
    mode, marker, occurrence = params[-3:]
    if (
        mode.name != "mode" or mode.optional
        or _named_hard_enum(packet, mode.parse_symbol, hard_enums, "TimeModeSet") != ("set",)
        or (marker.name, marker.parse_symbol, marker.optional) != ("timeMarkerName", _CLOCK_MARKER_SYMBOL, False)
        or occurrence.name != "timeMarkerOccurrence" or not occurrence.optional
        or _named_hard_enum(packet, occurrence.parse_symbol, hard_enums, "TimeMarkerOccurrence") is None
    ):
        return False
    if len(params) == 3:
        return prefix == [("set",)]
    clock = prefix[1]
    return (
        prefix[0] == ("of",) and isinstance(clock, int) and packet.soft_enums[clock].name == "WorldClocks"
        and [(param.name, param.optional) for param in params[:2]] == [("command", False), ("clockName", False)]
    )


def _loot_table_tools(packet, params, index: int, hard_enums, prefix) -> _LootTools | None:
    if (
        index < 3 or len(params) != index + 2 or params[0].name != "target"
        or prefix[0] not in (("spawn",), ("give",), ("insert",), ("replace",))
    ):
        return None
    source, table, tool = params[index - 1:]
    if (
        source.name != "source" or source.optional
        or _named_hard_enum(packet, source.parse_symbol, hard_enums, "SourceLoot") != ("loot",)
        or (table.name, table.parse_symbol, table.optional) != ("loot_table", _STRING_SYMBOL, False)
        or tool.name != "<tool>|mainhand|offhand" or not tool.optional
    ):
        return None
    ref = _parameter_ref(tool.parse_symbol, hard_enums, len(packet.soft_enums))
    if isinstance(ref, int) and packet.soft_enums[ref].name == "Tool":
        return _LootTools(ref)
    return None


def _jigsaw_prefix(packet, params, hard_enums) -> _CompletionPrefix | None:
    if len(params) != 8:
        return None
    action, pool, target, depth, position, keep, entities, water = params
    if (
        action.name != "action" or action.optional
        or _named_hard_enum(packet, action.parse_symbol, hard_enums, "PlaceJigsawAction") != ("jigsaw",)
        or tuple((param.name, param.parse_symbol, param.optional) for param in (pool, target, depth, position)) != (
            ("pool", _FILE_PATH_SYMBOL, False), ("jigsawTarget", _STRING_SYMBOL, False),
            ("maxDepth", _INTEGER_SYMBOL, False), ("pos", _POSITION_SYMBOLS[0], True),
        )
        or not all(param.optional for param in (keep, entities, water))
        or (keep.name, entities.name, water.name) != ("keepJigsaws", "includeEntities", "liquidSettings")
    ):
        return None
    boolean = _named_hard_enum(packet, keep.parse_symbol, hard_enums, "Boolean")
    liquid = _named_hard_enum(packet, water.parse_symbol, hard_enums, "LiquidSettings")
    if boolean == ("true", "false") and entities.parse_symbol == keep.parse_symbol and liquid is not None:
        return (("jigsaw",), "jigsaw-pool", "resource-id", "integer", "position", boolean, boolean, liquid)
    return None


def _completion_prefix(
    packet, params, hard_enums: tuple[tuple[str, ...], ...], *, command_name: str, protocol_number: int,
) -> _CompletionPrefix:
    if (
        protocol_number == 2225 and command_name == "teleport"
        and (rotated := _teleport_rotation_prefix(packet, params, hard_enums)) is not None
    ):
        return rotated
    if (
        protocol_number == 2225 and command_name == "summon"
        and (rotated := _summon_rotation_prefix(packet, params, hard_enums)) is not None
    ):
        return rotated
    if (
        protocol_number == 2225 and command_name == "schedule"
        and (delayed := _schedule_delay_prefix(packet, params, hard_enums)) is not None
    ):
        return delayed
    if (
        protocol_number == 2225 and command_name == "place"
        and (jigsaw := _jigsaw_prefix(packet, params, hard_enums)) is not None
    ):
        return jigsaw
    if (
        protocol_number == 2225 and command_name == "xp" and len(params) == 2
        and params[0].name == "amount" and not params[0].optional
        and _advertised_postfix(packet, params[0].parse_symbol) == "l"
        and (params[1].name, params[1].parse_symbol, params[1].optional) == ("player", _SELECTION_SYMBOL, True)
    ):
        return ("xp-levels", "selection")
    if (
        protocol_number == 2225 and command_name == "dialogue" and len(params) == 4
        and params[0].name == "change" and not params[0].optional
        and _named_hard_enum(packet, params[0].parse_symbol, hard_enums, "DialogueChangeAction") == ("change",)
        and tuple((param.name, param.parse_symbol, param.optional) for param in params[1:]) == (
            ("npc", _SELECTION_SYMBOL, False), ("sceneName", _STRING_SYMBOL, False), ("players", _SELECTION_SYMBOL, True),
        )
    ):
        return (("change",), "single-entity-target", "resource-id", "selection")
    if (
        protocol_number == 2225 and command_name == "spreadplayers"
        and tuple((param.name, param.parse_symbol, param.optional) for param in params) == (
            ("x", _RVAL_SYMBOL, False), ("z", _RVAL_SYMBOL, False),
            ("spreadDistance", _VAL_SYMBOL, False), ("maxRange", _VAL_SYMBOL, False),
            ("victim", _SELECTION_SYMBOL, False), ("maxHeight", _RVAL_SYMBOL, True),
        )
    ):
        return ("relative-pair", "decimal", "decimal", "selection")
    soft_enum_count = len(packet.soft_enums)
    result = []
    for index, param in enumerate(params):
        if param.parse_symbol == _WILDCARD_SELECTION_SYMBOL and not param.optional:
            result.append(None)
        elif param.parse_symbol == _SELECTION_SYMBOL and command_name != "tell":
            if protocol_number == 2225 and _is_single_entity_before_collision_flags(
                packet, params, index, hard_enums, result,
            ):
                result.append("single-entity-target")
            else:
                result.append("selection")
        elif (
            protocol_number == 2225 and param.parse_symbol == _STRING_SYMBOL and param.name == "name" and not param.optional
            and _is_structure_name(packet, params, index, hard_enums, result)
        ):
            result.append("structure-name")
        elif (
            protocol_number == 2225 and command_name == "time" and index == len(params) - 2
            and _clock_marker_prefix(packet, params, hard_enums, result)
        ):
            result.append("clock-marker")
        elif (
            protocol_number == 2225 and command_name == "loot" and param.parse_symbol == _STRING_SYMBOL
            and (tools := _loot_table_tools(packet, params, index, hard_enums, result)) is not None
        ):
            return (*result, "loot-table", tools)
        elif (
            protocol_number == 2225 and command_name == "music" and index == 1 and len(params) == 5
            and params[0].name == "action" and not params[0].optional and result in ([("play",)], [("queue",)])
            and tuple((argument.name, argument.parse_symbol, argument.optional) for argument in params[1:4]) == (
                ("trackName", _STRING_SYMBOL, False), ("volume", _VAL_SYMBOL, True), ("fadeSeconds", _VAL_SYMBOL, True),
            )
            and params[4].name == "repeatMode" and params[4].optional
            and _named_hard_enum(packet, params[4].parse_symbol, hard_enums, "MusicRepeatMode") is not None
        ):
            result.append("resource-id")
        elif (
            protocol_number == 2225 and command_name == "playsound" and index == 0 and len(params) >= 2
            and (param.name, param.parse_symbol, param.optional) == ("sound", _STRING_SYMBOL, False)
            and (params[1].name, params[1].parse_symbol, params[1].optional) == ("player", _SELECTION_SYMBOL, True)
        ):
            result.append("resource-id")
        elif protocol_number == 2225 and param.parse_symbol == _BLOCK_STATES_SYMBOL:
            result.append("block-states")
        elif (
            protocol_number == 2225 and command_name == "camera" and index >= 4 and param.parse_symbol == _RVAL_SYMBOL
            and (tail := _camera_rotation_tail(packet, params, index, result, hard_enums)) is not None
        ):
            return (*result, "relative-pair", *tail)
        elif (
            protocol_number == 2225 and command_name == "tickingarea" and index == len(params) - 2
            and param.parse_symbol == _STRING_SYMBOL and param.name == "name"
            and (
                (param.optional and result in ([("add",), "position", "position"],
                                               [("add",), ("circle",), "position", "integer"]))
                or (not param.optional and result == [("preload",)])
            )
            and params[-1].name == "preload" and params[-1].optional
            and _parameter_ref(params[-1].parse_symbol, hard_enums, soft_enum_count) == ("true", "false")
        ):
            result.append("tickingarea-name" if param.optional else "preload-name")
        elif (
            protocol_number == 2225 and command_name == "scoreboard" and index == 4 and len(params) == 7
            and param.parse_symbol == _SCOREBOARD_OPERATOR_SYMBOL and param.name == "operation"
            and result[:3] == [("players",), ("operation",), None] and _is_scoreboard_objective(packet, result[3])
            and params[5].name == "selector" and params[5].parse_symbol == _WILDCARD_SELECTION_SYMBOL
            and params[6].name == "objective"
            and _is_scoreboard_objective(packet, _parameter_ref(params[6].parse_symbol, hard_enums, soft_enum_count))
            and not any(parameter.optional for parameter in params)
        ):
            result.append("scoreboard-operator")
        elif (ref := _parameter_ref(param.parse_symbol, hard_enums, soft_enum_count)) is not None:
            result.append(ref)
        else:
            # Later parameters cannot be reached through an unsupported parameter.
            break
    return tuple(result)


def _is_scoreboard_numeric_overload(packet, params, prefix: _CompletionPrefix) -> bool:
    # Protocol 2225 shares this native overload across set, add, and remove.
    if len(params) != 5 or len(prefix) != 5 or any(param.optional for param in params):
        return False
    category, action, target, objective, count = prefix
    return (
        isinstance(category, tuple) and packet.enums[params[0].parse_symbol & 0xFFFFF].name == "ScoreboardPlayersCategory"
        and isinstance(action, tuple) and packet.enums[params[1].parse_symbol & 0xFFFFF].name == "ScoreboardPlayersNumAction"
        and target is None and _is_scoreboard_objective(packet, objective)
        and count == "integer"
    )


def _score_chain_parameters(packet, params, hard_enums, soft_enum_count: int, index: int) -> _CompletionPrefix | None:
    if (
        len(params) not in (6, 7) or any(param.optional for param in params[:-1])
        or (params[-1].name, params[-1].parse_symbol, params[-1].optional) != ("chainedCommand", 0x08100000 + index, True)
    ):
        return None
    score, target, objective, *operands, _ = params
    objective_ref = _parameter_ref(objective.parse_symbol, hard_enums, soft_enum_count)
    if (
        _parameter_ref(score.parse_symbol, hard_enums, soft_enum_count) != ("score",)
        or (target.name, target.parse_symbol) != ("target", _SELECTION_SYMBOL)
        or objective.name != "objective" or not _is_scoreboard_objective(packet, objective_ref)
    ):
        return None
    if len(operands) == 2:
        mode, score_range = operands
        if (
            _parameter_ref(mode.parse_symbol, hard_enums, soft_enum_count) == ("matches",)
            and (score_range.name, score_range.parse_symbol) == ("range", _SCORE_RANGE_SYMBOL)
        ):
            return (("score",), "@s", objective_ref, ("matches",), "score-range")
    else:
        comparison, source, source_objective = operands
        source_ref = _parameter_ref(source_objective.parse_symbol, hard_enums, soft_enum_count)
        if (
            (comparison.name, comparison.parse_symbol) == ("operation", _SCORE_COMPARISON_SYMBOL)
            and (source.name, source.parse_symbol) == ("source", _SELECTION_SYMBOL)
            and source_objective.name == "objective" and _is_scoreboard_objective(packet, source_ref)
        ):
            return (("score",), "@s", objective_ref, "score-comparison", "@s", source_ref)
    return None


def _chained_groups(packet, record, hard_enums, soft_enum_count: int, protocol_number: int) -> _ChainedGroups:
    groups = {}
    for index in dict.fromkeys(getattr(record, "chained_subcommand_indexes", ())):
        if not 0 <= index < len(packet.chained_subcommands):
            continue
        group = packet.chained_subcommands[index]
        native_execute = record.name == "execute" and group.name == "ExecuteChainedOption_0"
        values = packet.chained_subcommand_values
        by_enum = {}
        for relation in group.values:
            value_index = relation.sub_command_first_value
            if 0 <= value_index < len(values):
                by_enum.setdefault(relation.sub_command_second_value, set()).add(values[value_index])

        overloads = []
        for overload in record.overloads:
            if not overload.is_chaining or not overload.params:
                continue
            first, *rest = overload.params
            symbol = first.parse_symbol
            enum_values = _parameter_ref(symbol, hard_enums, soft_enum_count)
            if first.optional or not isinstance(enum_values, tuple):
                continue
            allowed = by_enum.get(symbol & 0xFFFFF, ())
            first_values = tuple(value for value in enum_values if value in allowed)
            if not first_values:
                continue
            if (
                protocol_number == 2225 and native_execute and first_values == ("rotated",)
                and tuple((param.name, param.parse_symbol, param.optional) for param in rest) == (
                    ("yaw", _RVAL_SYMBOL, False), ("pitch", _RVAL_SYMBOL, False),
                    ("chainedCommand", 0x08100000 + index, False),
                )
            ):
                overloads.append(_ChainedOverload((first_values, "relative-pair"), index))
                continue
            if (
                protocol_number == 2225 and native_execute and all(value in ("if", "unless") for value in first_values)
                and (score_parameters := _score_chain_parameters(packet, rest, hard_enums, soft_enum_count, index))
            ):
                overloads.append(_ChainedOverload((first_values, *score_parameters), index))
                continue
            if (
                protocol_number == 2225 and native_execute and first_values == ("align",)
                and tuple((param.name, param.parse_symbol, param.optional) for param in rest) == (
                    ("axes", _STRING_SYMBOL, False), ("chainedCommand", 0x08100000 + index, False),
                )
            ):
                overloads.append(_ChainedOverload((first_values, "axis-set"), index))
                continue
            parameters: list[_CompletionRef] = [first_values]
            continuation = None
            for position, param in enumerate(rest):
                symbol = param.parse_symbol
                if (ref := _parameter_ref(symbol, hard_enums, soft_enum_count)) is not None:
                    parameters.append(ref)
                    continue
                if (
                    native_execute and symbol == _BLOCK_STATES_SYMBOL and param.name == "blockStates"
                    and position == 3 and len(rest) == 5 and not any(p.optional for p in rest[:-1])
                    and all(value in ("if", "unless") for value in first_values)
                    and parameters[1] == ("block",) and rest[1].parse_symbol == _POSITION_SYMBOLS[0]
                    and isinstance(parameters[3], tuple) and packet.enums[rest[2].parse_symbol & 0xFFFFF].name == "Block"
                    and rest[-1].parse_symbol == 0x08100000 + index
                ):
                    parameters.append("block-states")
                    continue
                if position == len(rest) - 1:
                    if symbol & 0xFFF00000 == 0x08100000:
                        continuation = symbol & 0xFFFFF
                    elif symbol == 0x0010005A:  # Protocol 2225's embedded command parameter.
                        continuation = "command"
                break
            # The target symbol is shared with player-only and single-entity
            # arguments. Widen only these native branches that rejoin their chain.
            if native_execute and continuation == index and len(rest) in (2, 3):
                target = rest[-2]
                origin_branch = len(rest) == 2 and target.name == "origin" and first_values in (("as",), ("at",))
                entity_branch = (
                    len(rest) == 3 and not rest[0].optional and target.name == "target" and parameters[1] == ("entity",)
                    and all(value in ("if", "unless") for value in first_values)
                )
                if target.parse_symbol == _SELECTION_SYMBOL and not target.optional and (origin_branch or entity_branch):
                    parameters[-1] = "execute-target"
                elif (
                    protocol_number == 2225 and len(rest) == 3 and first_values == ("positioned",)
                    and parameters[1] == ("as",) and rest[0].name == "secondary subcommand" and not rest[0].optional
                    and target.name == "origin" and target.parse_symbol == _SELECTION_SYMBOL and not target.optional
                    and rest[-1].name == "chainedCommand" and not rest[-1].optional
                ):
                    parameters[-1] = "self-or-player"
            overloads.append(_ChainedOverload(tuple(parameters), continuation))
        if overloads:
            groups[index] = tuple(overloads)
    return groups


def _command_advertisement(packet, protocol_number: int) -> _CommandAdvertisement:
    values = packet.enum_values
    hard_enums = tuple(
        tuple(dict.fromkeys(values[index] for index in enum.values if 0 <= index < len(values)))
        for enum in packet.enums
    )
    selector_types = [values for enum, values in zip(packet.enums, hard_enums) if enum.name == "EntityTypeSelector"]
    soft_enums = [(enum.name, tuple(dict.fromkeys(enum.values))) for enum in packet.soft_enums]
    commands = []
    overloads = {}
    player_target_commands = set()
    scoreboard_player_overloads = {}
    chained_overloads = {}
    name_counts = Counter()
    for record in packet.commands:
        alias_enum = record.alias_enum
        aliases = hard_enums[alias_enum] if 0 <= alias_enum < len(hard_enums) else ()
        commands.append(CommandCatalogEntry(record.name, aliases))
        names = tuple(name for name in dict.fromkeys((record.name, *aliases)) if name)
        name_counts.update(names)
        # Protocol 2225's native tell uses this required first target parameter.
        if record.name == "tell" and any(
            not getattr(overload, "is_chaining", False) and overload.params
            and overload.params[0].parse_symbol == _SELECTION_SYMBOL and not overload.params[0].optional
            for overload in record.overloads
        ):
            player_target_commands.update({"tell", *aliases} & {"tell", "w", "msg"})
        prefixes = []
        scoreboard_targets = []
        for overload in record.overloads:
            if getattr(overload, "is_chaining", False):
                continue
            params = overload.params
            prefix = _completion_prefix(
                packet, params, hard_enums, command_name=record.name, protocol_number=protocol_number,
            )
            if not prefix:
                continue
            prefixes.append(prefix)
            if (
                record.name == "scoreboard" and len(prefix) >= 3 and prefix[2] is None
                and all(isinstance(ref, (int, tuple)) for ref in prefix[:2])
            ):
                scoreboard_targets.append((prefix, _is_scoreboard_numeric_overload(packet, params, prefix)))
        groups = _chained_groups(packet, record, hard_enums, len(soft_enums), protocol_number)
        if prefixes or groups:
            for name in names:
                if prefixes:
                    overloads.setdefault(name, []).extend(prefixes)
                if scoreboard_targets:
                    scoreboard_player_overloads.setdefault(name, []).extend(scoreboard_targets)
                if groups:
                    chained_overloads.setdefault(name, []).append(groups)
    return _CommandAdvertisement(
        CommandCatalog(tuple(commands)), {name: tuple(items) for name, items in overloads.items()}, soft_enums,
        player_target_commands, scoreboard_player_overloads, chained_overloads,
        {name for name, count in name_counts.items() if count == 1},
        frozenset(selector_types[0]) if len(selector_types) == 1 else frozenset(),
    )


def _command_request(binding, command: str, player_uuid: uuid.UUID, player_id: int):
    origin = binding.CommandOriginData(type=binding.CommandOriginType.PLAYER, uuid=player_uuid,
                                       request_id=uuid.uuid4().hex, player_id=player_id)
    packet = binding.CommandRequestPacket(command=command, origin=origin, internal_source=False)
    if hasattr(packet, "version"):
        packet.version = binding.CurrentCmdVersion.LATEST
    return packet


def _quote_player_name(name: str) -> str:
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _literal_player_token(name: str) -> str:
    return name if " " not in name and _LITERAL_PLAYER_NAME.fullmatch(name) else _quote_player_name(name)


def _player_tokens(prefix: str, names: Iterable[str], *, escapes: bool = False) -> Iterable[str]:
    quoted = escapes and prefix.startswith('"')
    for name in names:
        if not name or not (name.isprintable() if escapes else _LITERAL_PLAYER_NAME.fullmatch(name)):
            continue
        if (_quote_player_name(name) if quoted else name).startswith(prefix):
            yield _literal_player_token(name)


def _command_names(catalog: CommandCatalog, token: str) -> tuple[str, ...]:
    prefix = token.removeprefix("/")
    return tuple(dict.fromkeys(
        name for entry in catalog.commands for name in (entry.name, *entry.aliases)
        if name and name.startswith(prefix)
    ))


@dataclass(frozen=True, slots=True)
class _CommandBlockOptions:
    requires_redstone: bool
    conditional: bool
    name: str
    filtered_name: str
    # Output can change while the edit waits without changing its settings.
    last_output: str = field(compare=False)
    track_output: bool
    tick_delay: int
    execute_on_first_tick: bool


def _command_block_snapshot(
    blocks: Blocks, position: tuple[int, int, int],
) -> tuple[BlockStateObservation, _CommandBlockOptions]:
    block = blocks.observed_block_state(position)
    if block is None or block.name not in _COMMAND_BLOCK_MODES:
        raise RuntimeError("a supported command block must be observed at the target position")
    root = blocks.observed_block_entity(position)
    actor_id = root["id"] if root is not None and "id" in root else None
    if not isinstance(actor_id, nbt.StringTag) or actor_id.value != "CommandBlock":
        raise RuntimeError("CommandBlock NBT must be observed at the target position")
    try:
        auto, conditional, track_output, first_tick = (
            root[key] for key in ("auto", "conditionalMode", "TrackOutput", "ExecuteOnFirstTick")
        )
        name, last_output, delay = root["CustomName"], root["LastOutput"], root["TickDelay"]
    except KeyError:
        raise RuntimeError("command block configuration is missing or invalid") from None
    filtered_name = root["FilteredCustomName"] if "FilteredCustomName" in root else None
    if (any(not isinstance(tag, nbt.ByteTag) or tag.value not in (0, 1)
            for tag in (auto, conditional, track_output, first_tick))
            or not isinstance(name, nbt.StringTag)
            or (filtered_name is not None and not isinstance(filtered_name, nbt.StringTag))
            or not isinstance(last_output, nbt.StringTag)
            or not isinstance(delay, nbt.IntTag) or delay.value < 0):
        raise RuntimeError("command block configuration is missing or invalid")
    return block, _CommandBlockOptions(
        not auto.value, bool(conditional.value), name.value,
        "" if filtered_name is None else filtered_name.value, last_output.value,
        bool(track_output.value), delay.value, bool(first_tick.value),
    )


class Commands:
    def __init__(
        self, packets, player_uuid: uuid.UUID, player_unique_id: int, *,
        initial_catalog_packets: Iterable[RawPacket] = (), initial_commands_enabled: bool | None = None,
        _on_chat_output: Callable | None = None,
    ):
        self.packets = packets
        self.player_uuid = player_uuid
        self.player_unique_id = player_unique_id
        self._on_chat_output = _on_chat_output
        # The high half identifies this connection and carries the UUIDv8 version bits.
        self._command_origin_prefix = (secrets.randbits(64) & ~(0xF << 12)) | (8 << 12)
        self._submitted_command_sequence = 0
        self._lock = asyncio.Lock()
        self._command_block_lock = asyncio.Lock()
        self._server_disconnected = False
        self._closed = False
        self._command_block_edits: set[asyncio.Future[Exception]] = set()
        self._advertisement: _CommandAdvertisement | None = None
        self._commands_enabled = initial_commands_enabled
        self._subscriptions = ()
        for raw in initial_catalog_packets:
            self._on_packet(raw)

    def start(self) -> None:
        if not self._subscriptions:
            self._subscriptions = (
                self.packets.subscribe_raw(self._on_packet),
                self.packets.subscribe_reader_end(self._on_reader_end),
            )

    def close(self) -> None:
        self._closed = True
        self._end_command_block_edits(ConnectionError, _EDIT_DISCONNECT_ERROR)
        for unsubscribe in self._subscriptions:
            unsubscribe()
        self._subscriptions = ()
        self._advertisement = None
        self._commands_enabled = None

    def _on_reader_end(self, _cause) -> None:
        self.close()

    def _end_command_block_edits(self, error_type: type[Exception], message: str) -> None:
        for failure in self._command_block_edits:
            if not failure.done():
                failure.set_result(error_type(message))

    @property
    def command_catalog(self) -> CommandCatalog | None:
        return None if self._advertisement is None else self._advertisement.catalog

    @property
    def commands_enabled(self) -> bool | None:
        return self._commands_enabled

    def complete_name(self, prefix: str) -> tuple[str, ...] | None:
        """Match advertised names and aliases in their original spelling."""
        catalog = self.command_catalog
        if catalog is None:
            return None
        if any(character.isspace() for character in prefix):
            raise ValueError("command-name prefix must not contain whitespace")
        return _command_names(catalog, prefix)

    def complete_command(self, text: str) -> tuple[str, ...] | None:
        """Match the current name or advertised enum argument at the end of text."""
        completion = self.complete_command_with_span(text)
        return None if completion is None else completion.tokens

    def complete_command_with_span(self, text: str, player_names: Iterable[str] = ()) -> CommandCompletion | None:
        """Match at the end of text using the current advertisement and player names."""
        advertisement = self._advertisement
        if advertisement is None:
            return None
        end = len(text)
        spans = list(_COMMAND_WORD.finditer(text))
        words = [word.group() for word in spans]
        if not words:
            return CommandCompletion(end, end, _command_names(advertisement.catalog, ""))
        if not text[-1].isspace():
            if len(words) == 1:
                token = words[0]
                start = end - len(token.removeprefix("/"))
                return CommandCompletion(start, end, _command_names(advertisement.catalog, token))
            prefix = words.pop()
        else:
            prefix = ""
        command_at = (0, 0)
        name = words[0].removeprefix("/")
        names = dict.fromkeys(player_names)
        matches = {}
        while True:
            completion, embedded = advertisement.complete_arguments(name, text, spans, words, command_at, prefix, names)
            if not matches:
                start = completion.start
            if start == completion.start:
                matches.update(dict.fromkeys(completion.tokens))
            if len(embedded) != 1:
                break
            # The matched overload consumed at least one argument before this slot.
            command_at, = embedded
            command_word, offset = command_at
            if command_word == len(words):
                break
            name = words[command_word][offset:]
            if name.startswith("/") or name not in advertisement.unique_command_names:
                break
        return CommandCompletion(start, end, tuple(matches))

    def _on_packet(self, raw: RawPacket) -> None:
        protocol = self.packets.protocol
        binding = protocol.binding
        if raw.packet_id == binding.AvailableCommandsPacket.ID:
            self._advertisement = _command_advertisement(protocol.decode(raw), protocol.number)
        elif raw.packet_id == binding.UpdateSoftEnumPacket.ID:
            if self._advertisement is not None:
                self._advertisement.update_soft_enum(protocol.decode(raw), binding.SoftEnumUpdateType)
        elif raw.packet_id == binding.SetCommandsEnabledPacket.ID:
            self._commands_enabled = bool(protocol.decode(raw).commands_enabled)
        elif raw.packet_id == binding.DisconnectPacket.ID:
            self._server_disconnected = True
            self.close()
        elif raw.packet_id == binding.ChangeDimensionPacket.ID:
            self._end_command_block_edits(RuntimeError, _EDIT_DIMENSION_ERROR)
        elif (self._on_chat_output is not None and protocol.number == 2225
              and raw.packet_id == binding.CommandOutputPacket.ID):
            try:
                response = protocol.decode(raw)
            except DecodeError:
                return  # A raw command waiter handles its own decode errors.
            origin = response.origin_data
            if origin.type != binding.CommandOriginType.PLAYER:
                return
            if origin.uuid != self.player_uuid and not self._owns_command_origin(origin.uuid):
                return
            self._on_chat_output(response)

    def _command_origin_uuid(self, sequence: int) -> uuid.UUID:
        return uuid.UUID(int=(self._command_origin_prefix << 64) | _COMMAND_ORIGIN_VARIANT | sequence)

    def _owns_command_origin(self, origin: uuid.UUID) -> bool:
        value = origin.int
        sequence = value & _COMMAND_ORIGIN_SEQUENCE_MASK
        return (
            value >> 64 == self._command_origin_prefix
            and ((value >> 62) & 3) == 2
            and 0 < sequence <= self._submitted_command_sequence
        )

    def _request(self, command: str, *, origin_uuid: uuid.UUID | None = None):
        return _command_request(self.packets.protocol.binding, command,
                                self.player_uuid if origin_uuid is None else origin_uuid, self.player_unique_id)

    async def send(self, command: str) -> None:
        if not command.startswith("/"):
            command = f"/{command}"
        async with self._lock:
            await self.packets.send(self._request(command))

    async def execute(self, command: str, *, timeout: float = 15):
        """Submit a command and return the next typed BDS command-text response.

        BDS 1.26.52 sends TextPacket(TEXT_OBJECT) without a request ID, not a
        CommandOutputPacket. Commands from this player are serialized, but other
        server text can still interleave: inspect the feedback and server effect.
        """
        binding = self.packets.protocol.binding
        text = binding.TextPacket

        def matches(packet):
            body = getattr(packet, "body", packet)
            return body.type == TextPacketType.TEXT_OBJECT and (body is packet or isinstance(body, text.MessageOnly))

        async with self._lock:
            return await self._request_feedback(self._request(command), text.ID, matches, timeout=timeout)

    async def execute_output(self, command: str, *, timeout: float = 15):
        if not isfinite(timeout):
            raise ValueError("command output timeout must be finite")
        if timeout <= 0:
            raise TimeoutError(_OUTPUT_TIMEOUT_ERROR)

        deadline = asyncio.get_running_loop().time() + timeout
        binding = self.packets.protocol.binding
        if not command.startswith("/"):
            command = f"/{command}"
        async with asyncio.timeout_at(deadline), self._lock:
            sequence = self._submitted_command_sequence + 1
            if sequence > _COMMAND_ORIGIN_SEQUENCE_MASK:
                raise OverflowError("command origin UUID sequence exhausted")
            origin_uuid = self._command_origin_uuid(sequence)
            packet = self._request(command, origin_uuid=origin_uuid)

            def matches(response):
                # BDS echoes this UUID and can clear the request ID and player ID.
                origin = response.origin_data
                return (self._submitted_command_sequence == sequence
                        and origin.type == binding.CommandOriginType.PLAYER and origin.uuid == origin_uuid)

            def submit():
                if self._closed:
                    raise ConnectionError(_DISCONNECT_ERROR)
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError(_OUTPUT_TIMEOUT_ERROR)
                self._submitted_command_sequence = sequence

            return await self._request_feedback(
                packet, binding.CommandOutputPacket.ID, matches, timeout=None, before_send=submit,
            )

    async def _request_feedback(self, packet, packet_id, matches, *, timeout, before_send=None):
        protocol = self.packets.protocol
        disconnect = protocol.binding.DisconnectPacket.ID
        feedback = None

        def observe(raw):
            nonlocal feedback
            if raw.packet_id == disconnect:
                return True
            response = protocol.decode(raw)
            if matches(response):
                feedback = response
                return True
            return False

        if self._server_disconnected:
            raise ConnectionError(_DISCONNECT_ERROR)
        # Arm before send: a quick server response must not be lost.
        waiting = self.packets.expect_packet(
            (packet_id, disconnect), match=observe, timeout=timeout,
        )
        tasks = [waiting]
        try:
            if self._server_disconnected:
                raise ConnectionError(_DISCONNECT_ERROR)
            if before_send is None:
                await self.packets.send(packet)
            else:
                sending = asyncio.create_task(self.packets.send(packet, _before_send=before_send))
                tasks.append(sending)
                # A disconnect or reader error can arrive while the send is blocked.
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if waiting not in done and not self.packets._reader_end_result()[0]:
                    sending.result()
            response = await waiting
            if response.packet_id == disconnect:
                raise ConnectionError(_DISCONNECT_ERROR)
            if before_send is not None:
                await sending
            return feedback
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def set_command_block(
        self, blocks: Blocks, position: tuple[int, int, int], command: str, *,
        timeout: float, mode: str | None = None, always_active: bool | None = None,
        conditional: bool | None = None, track_output: bool | None = None,
    ) -> BlockEntityUpdate:
        if (not isinstance(position, (tuple, list)) or len(position) != 3
                or any(type(axis) is not int or not -(1 << 31) <= axis < (1 << 31) for axis in position)):
            raise ValueError("command block position must contain three signed 32-bit integers")
        position = tuple(position)
        if not isinstance(command, str):
            raise ValueError("command block command must be a string")
        if mode is not None and (type(mode) is not str or mode not in _COMMAND_BLOCK_TYPES):
            raise ValueError("command block mode must be 'impulse', 'repeating', or 'chain'")
        for option, value in (
            ("always_active", always_active), ("conditional", conditional), ("track_output", track_output),
        ):
            if value is not None and type(value) is not bool:
                raise ValueError(f"command block {option} must be a bool")
        if not isfinite(timeout):
            raise ValueError("command block edit timeout must be finite")
        if timeout <= 0:
            raise TimeoutError("command block edit timed out")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        movement = blocks.movement
        dimension, epoch = blocks.dimension_id, movement._dimension_epoch
        failure: asyncio.Future[Exception] = loop.create_future()
        received: asyncio.Future[BlockEntityUpdate] = loop.create_future()
        send_started = False
        target_seen = False

        def require_context():
            if failure.done():
                raise failure.result()
            if self._closed or self.packets._reader_end_result()[0]:
                raise ConnectionError(_EDIT_DISCONNECT_ERROR)
            if movement._changing_dimension or movement._dimension_epoch != epoch or blocks.dimension_id != dimension:
                raise RuntimeError(_EDIT_DIMENSION_ERROR)
            if loop.time() >= deadline:
                raise TimeoutError("command block edit timed out")

        require_context()
        command.encode("utf-8")
        snapshot = _command_block_snapshot(blocks, position)
        initial_block, options = snapshot
        if mode is None:
            target_name = initial_block.name
            target_mode = _COMMAND_BLOCK_MODES[target_name]
        else:
            target_name, target_mode = _COMMAND_BLOCK_TYPES[mode]
        target_auto = not options.requires_redstone if always_active is None else always_active
        target_conditional = options.conditional if conditional is None else conditional
        target_track_output = options.track_output if track_output is None else track_output
        expected_flags = ()
        if any(option is not None for option in (mode, always_active, conditional, track_output)):
            expected_flags = (
                ("auto", target_auto), ("conditionalMode", target_conditional), ("TrackOutput", target_track_output),
            )

        b = self.packets.protocol.binding
        update_type = b.CommandBlockUpdatePacket
        x, y, z = position
        target = update_type.BlockCommandData(
            block_pos=b.BlockPos(x=x, y=y, z=z), mode=target_mode,
            redstone_mode=not target_auto, is_conditional=target_conditional,
        )
        packet = update_type(
            target=target, command=command, last_output=options.last_output,
            name=options.name, filtered_name=options.filtered_name, track_output=target_track_output,
            tick_delay=options.tick_delay, execute_on_first_tick=options.execute_on_first_tick,
        )

        def observe(update: BlockEntityUpdate):
            if (not send_started or received.done() or failure.done() or movement._changing_dimension
                    or movement._dimension_epoch != epoch):
                return
            root = update.data
            if "id" not in root or "Command" not in root:
                return
            actor_id, text = root["id"], root["Command"]
            if (not isinstance(actor_id, nbt.StringTag) or actor_id.value != "CommandBlock"
                    or not isinstance(text, nbt.StringTag) or text.value != command):
                return
            block = blocks.observed_block_state(position)
            if block is None or block.name != target_name:
                return
            for key, value in expected_flags:
                if key not in root or not isinstance(tag := root[key], nbt.ByteTag) or tag.value != value:
                    return
            if conditional is not None and block.properties.get("conditional_bit") != target_conditional:
                return
            received.set_result(update)

        terrain_packets = (
            b.UpdateBlockPacket.ID, b.packet_id("UpdateSubChunkBlocksPacket"), b.packet_id("SubChunkPacket"),
            b.LevelChunkPacket.ID, b.NetworkChunkPublisherUpdatePacket.ID,
        )

        def observe_terrain(raw: RawPacket):
            nonlocal target_seen
            if failure.done() or raw.packet_id not in terrain_packets:
                return
            if send_started:
                block = blocks.observed_block_state(position)
                if block is None:
                    return
                if block.name == target_name:
                    target_seen = True
                elif target_seen or block.name != initial_block.name:
                    failure.set_result(RuntimeError("command block target changed while waiting for its update"))
                return
            # A replacement can clear the actor before a later packet describes a new one.
            current = blocks.observed_block(position)
            if (current is None or current.runtime_id != initial_block.runtime_id
                    or blocks._block_entity(position) is None):
                failure.set_result(RuntimeError("command block observation was invalidated before sending"))

        def before_send():
            nonlocal send_started
            require_context()
            if _command_block_snapshot(blocks, position) != snapshot:
                raise RuntimeError("command block or its configuration changed before sending")
            require_context()
            send_started = True

        async def edit():
            async with self._command_block_lock:
                require_context()
                await self.packets.send(packet, _before_send=before_send)
                return await received

        stop_updates = blocks.subscribe_block_entity_updates(observe, position=position, dimension_id=dimension)
        stop_terrain = self.packets.subscribe_raw(observe_terrain)
        self._command_block_edits.add(failure)
        editing = asyncio.create_task(edit())
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.wait((editing, failure), return_when=asyncio.FIRST_COMPLETED)
                require_context()
                return editing.result()
        finally:
            stop_updates()
            stop_terrain()
            self._command_block_edits.discard(failure)
            failure.cancel()
            received.cancel()
            if not editing.done():
                editing.cancel()
                await asyncio.gather(editing, return_exceptions=True)
            elif not editing.cancelled():
                editing.exception()
