"""Run local MCP scripts in workers that borrow the resident Bot's gameplay API."""

import asyncio
from collections import deque
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import astuple, fields, is_dataclass, replace
from enum import Enum
from fractions import Fraction
from functools import partial
from heapq import heappush, heapreplace
import inspect
import json
import logging
from math import isfinite
import multiprocessing
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, NotRequired, TypedDict
from uuid import UUID, uuid4

from bedrock_protocol import nbt

from . import navigation
from .beds import SleepRejected
from .blocks import BlockMatch, BlockObservation, Blocks, BlockUpdate, ColumnCoverageInvalidated, MiningFaceUnavailable
from .collection import BlockCollectionBatch, CountedBlockCollection, MixedCollectionBatch
from .collection_storage import CollectionStorage
from .entities import EntityState, PlayerListChange
from .inventory import _stack_snapshot
from .placement import BoatPlacementResult, EntityPlacementResult, PlacementResult
from .range_transfer import (
    RangeTransferResult, _DOUBLE_CHEST_SIZE, transfer_container_range, transfer_inventory_range, transfer_item,
    transfer_range,
)
from ._run_scope import RUN_SCOPE, RunSubscriptionScope, current_run_scope
from .trading import TradeManyResult
from .world_environment import WorldTime
from .world_feedback import BlockEvent, ParticleEvent, SoundEvent

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from .bot import Bot
    from .mcp_server import MCPPlayer


_MAX_RUNS = 32
_MAX_SOURCE = 1024 * 1024
_MAX_FRAME = 2 * 1024 * 1024
_MAX_OUTGOING_FRAMES = 64
_REPLY_FRAME_ERROR = "MCP script Bot reply exceeds the frame limit or contains unsupported data"
_MAX_PENDING = 64
_MAX_FILTER_SCANS = 8
_MAX_BLOCK_FILTER_CANDIDATES = 256 * 1024  # Shared across one run's active block scans.
_MAX_ENTITY_FILTER_CANDIDATES = 8 * 1024  # Bounds retained runtime IDs and matches per scan.
_OUTPUT_CHUNKS = 128
_MAX_OBSERVE_WAIT = 30
_CHUNK_SIZE = 2048
_State = Literal["running", "succeeded", "failed", "stopped"]
_StopReason = Literal["requested", "connection_released", "server_disconnect", "reader_end", "local_close"]
_Stream = Literal["stdout", "stderr", "log"]
_ScriptMode = Literal["asyncio", "worker"]

_RANGE_TRANSFERS = {
    "transfer_range": transfer_range,
    "transfer_item": transfer_item,
    "transfer_container_range": transfer_container_range,
    "transfer_inventory_range": transfer_inventory_range,
}
_CURSOR_TRANSFERS = (
    "take_inventory_to_cursor", "take_container_to_cursor", "place_one_from_cursor",
    "return_cursor_to_inventory", "return_cursor_to_container",
)
_WINDOW_TRANSFERS = ("quick_move_window_slot", "distribute_cursor", "collect_to_cursor")
_COLLECTION_STORAGE_CALLS = frozenset({"collect_targets", "collect_by_count", "collect_vein_by_count"})
_SPECIAL_MEMBERS = dict.fromkeys(("equip_creative_armor_by_name", "equip_creative_offhand_by_name"), "async")

# All public Bot members are exposed to scripts. The worker and host inspect
# the Bot class for the member kind, so no hard-coded capability list is needed.
def _member_kind(owner, name):
    if not isinstance(name, str) or name.startswith("_"):
        return None
    if name in _SPECIAL_MEMBERS:
        return _SPECIAL_MEMBERS[name]
    if name in _RANGE_TRANSFERS:
        return "async"
    try:
        owner_type = owner if isinstance(owner, type) else type(owner)
        descriptor = inspect.getattr_static(owner_type, name)
    except AttributeError:
        descriptor = None
    if isinstance(descriptor, property):
        return "property"
    try:
        member = getattr(owner, name)
    except AttributeError:
        return None
    if not callable(member):
        return "property"
    if inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member):
        return "async"
    if name.startswith("subscribe_"):
        return "subscribe"
    return "sync"


_RECORDS = {
    "anvil": "AnvilPreview",
    "beds": "BedObservation PlayerRespawnPoint",
    "block_raycast": "BlockRaycastResult MiningFaceResult",
    "blocks": "BlockUpdate BlockObservation BlockStateObservation DimensionBounds ColumnCoverage "
              "ColumnCoverageEvent BlockChange MiningTarget BlockMatch BlockSearchResult",
    "boss_bars": "BossBar",
    "chat": "ChatMessage",
    "collection": "BlockCollection BlockCollectionBatch CountedBlockCollection DropCollection MixedCollectionBatch",
    "collection_storage": "CollectionStorageResult",
    "compression": "SubmittedMovementInput",
    "containers": "ContainerWindow ContainerSlotChange FurnaceProgress BrewingProgress",
    "dimension_transition": "DimensionTransition",
    "enchanting": "EnchantOption Enchantment",
    "entities": "EntityState EntityGeometry PaintingSnapshot EntityAttribute EntityAttributeModifier EntityMovementUpdate "
                "EntityMovement EntityLifecycleEvent EntityHealthEvent EntityCursorResult EntitySpawn ItemPickup "
                "NavigationTarget PlayerEquipmentSnapshot VehicleLink VehicleLinkChange",
    "harvest": "HarvestTool HarvestToolAcquisition HarvestToolChest",
    "inventory": "CursorObservation HeldItemStack HeldItemSnapshot InventorySlotChange",
    "item_use": "ItemConsumption",
    "login": "SessionEnd",
    "movement": "BlockApproach FlightResult MovementState PositionObservation PredictedLanding PredictionStep",
    "navigation": "NavigationPlan NavigationEdit NavigationPassage NavigationResult "
                  "BlockFaceMatch BlockInteractionMatch BlockPlacementMatch",
    "placement": "PlacementResult PlacementInventoryChange EntityPlacementResult BoatPlacementResult",
    "player_state": "PlayerVitals PlayerEffect PlayerAbilities DeathEvent",
    "range_transfer": "RangeTransferResult RangeTransferStep",
    "recipes": "Recipe RecipeIngredient RecipeResult RecipeItemAmount RecipeDeltaPlan",
    "trading": "TradeItem TradeOffer TradeOffers TradeManyRequest TradeManyResult",
    "world_environment": "WorldClock WorldTime Weather WorldRule WorldSpawn",
    "world_feedback": "SoundEvent ParticleEvent BlockEvent VibrationPath BlockExplosionParticles",
}
_RECORDS = {(f"endpilot.{module}", name) for module, names in _RECORDS.items() for name in names.split()}
_INPUT_RECORDS = {cls.__name__: cls for cls in (
    navigation.FootGoal, navigation.XZGoal, navigation.NearXZGoal, navigation.YGoal, navigation.NearGoal,
    navigation.BlockFaceGoal, navigation.BlockInteractionGoal, navigation.BlockPlacementGoal,
    navigation.EntityNearGoal, navigation.EntityVisibilityGoal, navigation.AnyGoal, navigation.AllGoal,
    navigation.NavigationRules, navigation.NavigationCosts, navigation.BlockRef,
)}
_UNSUPPORTED_PARAMETERS = frozenset({"predicate", "match", "on_plan", "on_event", "tool_chest", "tool_chests"})
_FILTER_PARAMETERS = dict.fromkeys(("find_block", "find_blocks"), "predicate") | {
    "nearest_entity": "match", "nearest_player": "match",
}
_NATIVE_SLOT_MAPS = frozenset({
    "inventory_slots", "armor_slots", "container_slots", "wait_for_container_slots", "enchanting_slots",
})
_SLOT_MAPS = _NATIVE_SLOT_MAPS | {"crafting_slots"}
_ITEM_VERDICTS = frozenset({
    "move_inventory_item", "swap_inventory_items", "swap_cursor_with_inventory", "swap_cursor_with_container",
    "click_window_slot", "drop_cursor_item", "swap_window_slot_with_hotbar",
    "equip_armor", "unequip_armor", "equip_offhand", "unequip_offhand", "equip_creative_offhand_by_name",
    "equip_creative_armor_by_name",
    "drop_inventory_item",
    "take_from_container", "put_into_container", "swap_container_items",
    "craft_recipe_auto", "stage_crafting_ingredient", "return_crafting_ingredient",
    "craft_recipe_grid", "craft_recipe_grid_to_cursor", "apply_anvil", "apply_smithing",
    "stage_enchanting_item", "enchant", "take_enchanting_item",
})
_ERROR_FIELDS = {SleepRejected: "translation_key", ColumnCoverageInvalidated: "reason", MiningFaceUnavailable: "status"}
_ERROR_PROGRESS = {"collection_progress": (BlockCollectionBatch, CountedBlockCollection, MixedCollectionBatch),
                   "placement_progress": (PlacementResult, EntityPlacementResult, BoatPlacementResult),
                   "transfer_progress": (RangeTransferResult,),
                   "trade_progress": (TradeManyResult,)}
_ERROR_ATTRIBUTES = frozenset((*_ERROR_FIELDS.values(), *_ERROR_PROGRESS))


class _Started(TypedDict):
    run_id: str


class _Status(_Started):
    state: _State


class _Output(TypedDict):
    stream: _Stream
    text: str


class _Error(TypedDict):
    error_type: str
    message: str
    attributes: NotRequired[dict[str, Any]]


class _Observation(_Status):
    cursor: int
    lost: int
    output: list[_Output]
    result: Any
    error: _Error | None
    stop_reason: _StopReason | None


async def _equip_creative_offhand_by_name(bot: "Bot", name: str, amount: int = 1, *, timeout: float = 15):
    entry = bot._require_creative_inventory()._offhand_entry_by_name(name)
    return await bot.equip_creative_offhand(entry, amount, timeout=timeout)


def _creative_armor_entry_by_name(bot: "Bot", name: str):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_.-]+:[a-z0-9_./-]+", name):
        raise ValueError("name must be an exact namespaced item name")
    catalog = bot.creative_catalog
    if catalog is None:
        raise RuntimeError("the creative catalog has not been observed")
    matches = [entry for entry in catalog.entries if entry.item.name == name]
    if len(matches) != 1:
        raise ValueError(f"the creative catalog must contain exactly one {name} entry")
    if len({entry.net_id for entry in catalog.entries}) != len(catalog.entries):
        raise ValueError("a creative catalog network ID is duplicated")
    return matches[0]


async def _equip_creative_armor_by_name(bot: "Bot", name: str, armor_slot: int, *,
                                       replace: bool = False, timeout: float | None = 15):
    if timeout is not None:
        if type(timeout) not in (int, float):
            raise TypeError("timeout must be a number or None")
        try:
            valid = isfinite(timeout)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("timeout must be finite")
    entry = _creative_armor_entry_by_name(bot, name)
    return await bot.equip_creative_armor(entry, armor_slot, replace=replace, timeout=timeout)


def _record(values, *, item_buffer=False):
    return {"$endpilot": "item-record" if item_buffer else "record", "fields": values}


def _feedback_fields(event, registry):
    packet = event.packet
    if isinstance(event, SoundEvent):
        values = {"volume": event.volume, "pitch": event.pitch}
        if event.kind == "play":
            names = ("loop_count", "bypass_listener_range_check", "server_sound_handle", "playback_position_seconds")
        elif event.kind == "stop":
            names = ("stop_all", "stop_music_legacy")
        elif event.kind == "level":
            names = ("sound_event", "data", "actor_identifier", "actor", "is_global", "is_baby")
            fire = getattr(packet, "fire_at_position", None)
            values["fire_at_position"] = None if fire is None else (fire.x, fire.y, fire.z)
        elif event.kind == "level_event":
            names = ("event_id", "data")
        else:
            names = ("server_sound_handle",)
            update = packet.event
            values.update(update_kind=type(update).__name__, duration=getattr(update, "duration", None),
                          target_volume=getattr(update, "target_volume", None), seconds=getattr(update, "seconds", None))
    elif isinstance(event, ParticleEvent):
        values = {}
        names = ("vanilla_dimension_id", "actor_id", "molang_variables")
        if event.event_id is not None:
            names += ("event_id",)
            values["data"] = event.data
    else:
        values = {"note_pitch": event.note_pitch, "instrument_id": event.instrument_id,
                  "instrument_sound": event.instrument_sound}
        if event.kind == "record_started":
            values["server_sound_handle"] = event.server_sound_handle
        names = ("event_id", "b0", "b1")
        data = getattr(packet, "data", None)
        values["data"] = data if type(data) is int else None
    values.update((name, getattr(packet, name, None)) for name in names)
    return {name: _project(value, registry) for name, value in values.items()}


def _project_nbt(value):
    if isinstance(value, nbt.CompoundTag):
        return {str(key): _project_nbt(item) for key, item in value.items()}
    if isinstance(value, nbt.ListTag):
        return [_project_nbt(item) for item in value]
    if isinstance(value, (nbt.ByteArrayTag, nbt.IntArrayTag)):
        return list(value)
    if isinstance(value, nbt.Tag):
        return getattr(value, "value", str(value))
    return repr(value)


def _project(value, registry=None):
    """Project owned gameplay data without exposing SDK or native objects."""
    if isinstance(value, Enum):
        return value.name
    if value is None or type(value) in (bool, int, float, str):
        return value
    if type(value) is bytes:
        return value.hex()
    if type(value) is Fraction:
        return _record({"numerator": value.numerator, "denominator": value.denominator})
    if isinstance(value, nbt.Tag):
        return _project_nbt(value)
    if type(value) in (tuple, list, frozenset):
        return [_project(item, registry) for item in value]
    if type(value) in (dict, MappingProxyType) and all(type(key) in (str, int) for key in value):
        return {str(key): _project(item, registry) for key, item in value.items()}
    kind = type(value)
    if kind is PlayerListChange:
        # A roster wake only needs identity; skin images are unnecessary and can fill a worker frame.
        return _record({"action": value.action, "uuid": str(value.uuid)})
    if (kind.__module__, kind.__name__) in _RECORDS or _INPUT_RECORDS.get(kind.__name__) is kind:
        output = {field.name: _project(getattr(value, field.name), registry)
                  for field in fields(value) if not field.name.startswith("_") and field.name != "packet"}
        item_id = output.get("item_id")
        item_buffer = False
        if type(item_id) is int:
            output["item_name"] = None if registry is None else registry.name_for_id(item_id)
            item_buffer = type(getattr(value, "user_data_buffer", None)) is bytes
        if kind.__name__ == "BlockCollection":
            output["pickup_confirmed"] = value.pickup_confirmed
        elif kind.__name__ == "NavigationPlan":
            output["endpoint"] = _project(value.endpoint, registry)
        elif kind is WorldTime:
            output.update(daytime=value.daytime, day=value.day, observed_moon_phase=value.observed_moon_phase)
        elif kind is EntityState:
            output["visible_effect_ids"] = _project(value.visible_effect_ids, registry)
        elif kind in (RangeTransferResult, TradeManyResult):
            output["confirmed_count"] = value.confirmed_count
        elif isinstance(value, (SoundEvent, ParticleEvent, BlockEvent)):
            output.update(_feedback_fields(value, registry))
        return _record(output, item_buffer=item_buffer)
    if is_dataclass(value) and not isinstance(value, type):
        output = {
            field.name: _project(getattr(value, field.name), registry)
            for field in fields(value)
            if not field.name.startswith("_") and field.name != "packet"
        }
        return _record(output)
    raise TypeError(f"{kind.__name__} cannot cross the MCP script Bot connection")


def _snapshot(name, value, registry):
    if name in _NATIVE_SLOT_MAPS and value is not None:
        value = {slot: _stack_snapshot(item) for slot, item in value.items()}
    elif name == "offhand_item":
        value = _stack_snapshot(value)
    elif name in ("click_window_slot", "drop_cursor_item", "swap_window_slot_with_hotbar") and value is None:
        return None
    elif name in _ITEM_VERDICTS:
        return _record({"result": _record({"name": value.result.name}),
                        "client_request_id": _record({"raw_id": int(value.client_request_id.raw_id)})})
    elif name == "wait_for_container_close":
        if hasattr(value, "session_id"):
            return _record({"session_id": int(value.session_id), "kind": _project(value.kind),
                            "cause": _project(value.cause)})
        return _record({"container_id": int(value.container_id), "container_type": _project(value.container_type),
                        "server_initiated_close": value.server_initiated_close})
    elif name == "execute_command_output":
        origin, output = value.origin_data, value.output
        return _record({
            "origin_data": _record({"type": _project(origin.type), "uuid": str(origin.uuid),
                                    "request_id": origin.request_id, "player_id": origin.player_id}),
            "output": _record({
                "type": _project(output.type), "success_count": output.success_count, "data": output.data,
                "messages": [_record({"message_id": message.message_id, "successful": message.successful,
                                      "params": _project(message.params)}) for message in output.messages],
            }),
        })
    elif name == "capture_simulation_state" and value is not None:
        # Include the bounded private terrain for local stepping in the worker.
        return astuple(value)
    return _project(value, registry)


def _input_record(value):
    if isinstance(value, list):
        return tuple(_input_record(item) for item in value)
    if isinstance(value, dict):
        if value.get("$endpilot") != "record" or value.get("type") not in _INPUT_RECORDS:
            raise TypeError("expected a supported navigation goal or rules value")
        if not isinstance(value.get("fields"), dict):
            raise TypeError("expected fields for a navigation value")
        return _INPUT_RECORDS[value["type"]](**{key: _input_record(item) for key, item in value["fields"].items()})
    return value


def _tuples(value):
    if isinstance(value, list):
        return tuple(_tuples(item) for item in value)
    if isinstance(value, dict) and "$endpilot" in value:
        raise TypeError("unsupported SDK input record")
    return value


def _input_range(value, name):
    if not isinstance(value, dict) or value.get("$endpilot") != "range":
        return _tuples(value)
    bounds = tuple(value.get(key) for key in ("start", "stop", "step"))
    if not all(type(bound) is int for bound in bounds):
        label = "section" if name == "sections" else name
        raise TypeError(f"expected integer {label} range bounds")
    return range(*bounds)


def _input_terrain_columns(value):
    if not isinstance(value, dict) or value.get("$endpilot") != "terrain_columns":
        return _tuples(value)
    if value.keys() != {"$endpilot", "entries"} or not isinstance(value["entries"], list):
        raise TypeError("invalid MCP terrain column selection")
    columns = {}
    for entry in value["entries"]:
        if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], list):
            raise TypeError("invalid MCP terrain column entry")
        column = tuple(entry[0])
        Blocks._validate_column(column)
        if column in columns:
            raise ValueError("duplicate terrain column")
        columns[column] = _input_range(entry[1], "sections")
    return columns


def _collection_storage(value):
    if (not isinstance(value, dict) or value.keys() != {"$endpilot", "type", "fields"}
            or value["$endpilot"] != "record" or value["type"] != "CollectionStorage"
            or not isinstance(value["fields"], dict)):
        raise TypeError("storage must be a CollectionStorage")
    fields = value["fields"]
    if not isinstance(fields.get("position"), list):
        raise TypeError("expected a storage position")
    additional = fields.get("additional_positions", [])
    if not isinstance(additional, list) or not all(isinstance(position, list) for position in additional):
        raise TypeError("expected additional storage positions")
    return CollectionStorage(**{
        name: _input_range(item, name) if name in {"inventory_slots", "chest_slots"} else _tuples(item)
        for name, item in fields.items()
    })


def _bind(member, args, kwargs, *, allow_storage=False, allow_terrain_columns=False, allow_slot_range=False):
    bound = inspect.signature(member).bind(*args, **kwargs)
    for name, value in bound.arguments.items():
        if name in _UNSUPPORTED_PARAMETERS and value is not None:
            raise TypeError(f"{name} is unavailable through the MCP script Bot")
        if name in {"goal", "rules"}:
            value = _input_record(value)
        elif name == "player_uuid" and value is not None:
            if not isinstance(value, str):
                raise TypeError("player_uuid must be UUID text")
            value = UUID(value)
        elif name in {"sections", "source_slots", "destination_slots"}:
            value = _input_range(value, name)
        elif name == "slots" and allow_slot_range:
            value = _input_range(value, name)
            if isinstance(value, range) and len(value[:_DOUBLE_CHEST_SIZE + 1]) > _DOUBLE_CHEST_SIZE:
                raise ValueError("too many window slots")
        elif name == "columns" and allow_terrain_columns:
            value = _input_terrain_columns(value)
        elif name == "storage" and value is not None:
            if not allow_storage:
                raise TypeError("storage is unavailable through the MCP script Bot")
            value = _collection_storage(value)
        elif name == "against" and isinstance(value, dict):
            if value.get("$endpilot") != "record" or not isinstance(value.get("fields"), dict):
                raise TypeError("expected a block observation")
            data = {key: _tuples(item) for key, item in value["fields"].items()}
            value = (BlockObservation if "is_air" in data else BlockUpdate)(**data)
        elif name != "response":  # A form answer can be a JSON array.
            value = _tuples(value)
        bound.arguments[name] = value
    return bound


def _encode(frame):
    data = json.dumps(frame, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > _MAX_FRAME:
        raise ValueError("MCP script message exceeds the frame size limit")
    return data


def _invalid_constant(_name):
    raise ValueError("MCP script message contains a non-finite number")


def _read(pipe):
    frame = json.loads(pipe.recv_bytes(_MAX_FRAME), parse_constant=_invalid_constant)
    if not isinstance(frame, dict):
        raise ValueError("expected an MCP script message object")
    return frame


def _error(error, registry):
    detail = {"type": type(error).__name__, "message": str(error)}
    attributes = {}
    field = _ERROR_FIELDS.get(type(error))
    if field is not None and type(value := getattr(error, field, None)) is str:
        attributes[field] = _project(value, registry)
    for name, kinds in _ERROR_PROGRESS.items():
        value = getattr(error, name, None)
        if type(value) in kinds:
            attributes[name] = _project(value, registry)
    if attributes:
        detail["attributes"] = attributes
    return detail


def _reported_error(detail) -> _Error:
    if not isinstance(detail, dict) or not all(isinstance(detail.get(key), str) for key in ("type", "message")):
        raise ValueError("invalid MCP script error message")
    report = {"error_type": detail["type"], "message": detail["message"]}
    fields = detail.get("attributes", {})
    if not isinstance(fields, dict):
        raise ValueError("invalid MCP script error attributes")
    attributes = {key: value for key, value in fields.items() if key in _ERROR_ATTRIBUTES}
    if attributes:
        report["attributes"] = attributes
    return report


class _BlockFilterScan:
    # Shortest JSON field values and one comma between projected matches.
    _MIN_MATCH_BYTES = len(_encode(_project(BlockMatch((0, 0, 0), "", 0, 0)))) + 1

    def __init__(self, name, member, bound, allowance):
        candidates: list[BlockMatch] = []
        self.matches = []
        self.match_bytes = 0
        self.offset = 0
        self.page_sizes: list[int] = []
        self.limit = 1 if name == "find_block" else bound.arguments.get("limit")

        def record(candidate):
            if len(candidates) >= allowance:
                raise ValueError("too many observed blocks for this MCP script run's active filters")
            candidates.append(candidate)
            return False

        bound.arguments["predicate"] = record
        self.search = member(*bound.args, **bound.kwargs)
        self.candidates = tuple(candidates)
        if self.limit and (self.limit >= len(candidates) or self.limit * self._MIN_MATCH_BYTES - 1 > _MAX_FRAME):
            # A limit over the number of possible results or encodable matches
            # cannot affect any reply that fits. Skip retaining its ranking heap.
            self.limit = None
        self.complete = self.search.complete

    def _include(self, index, size):
        if self.limit is None and self.match_bytes > _MAX_FRAME:
            return  # The unbounded result cannot fit even if every later candidate is rejected.
        match = self.candidates[index]
        x, y, z = match.position
        # Keep the worst retained rank first when only the best `limit` survive.
        rank = (-match.distance_squared, -x, -y, -z, -index)
        entry = (rank, size, match)
        if self.limit is None:
            self.match_bytes += size
            if self.match_bytes > _MAX_FRAME:
                self.matches.clear()
            else:
                self.matches.append(entry)
        elif len(self.matches) < self.limit:
            heappush(self.matches, entry)
            self.match_bytes += size
        elif rank > self.matches[0][0]:
            _, previous_size, _ = heapreplace(self.matches, entry)
            self.match_bytes += size - previous_size

    def advance(self, decisions, registry, frame_budget):
        if len(decisions) != len(self.page_sizes):
            raise ValueError("expected one predicate decision for each block in the page")
        start = self.offset - len(self.page_sizes)
        for index, (decision, size) in enumerate(zip(decisions, self.page_sizes), start):
            if decision is None:
                self.complete = False
            elif decision is True:
                if self.limit != 0:
                    self._include(index, size)
            elif decision is not False:
                raise TypeError("predicate must return True, False, or None")

        if self.offset == len(self.candidates):
            return None

        page = []
        self.page_sizes = []
        page_bytes = 0
        # Leave room for notifications in the outgoing queue. A single large
        # candidate may use the whole frame when it fits with its envelope.
        page_budget = min(frame_budget, _MAX_FRAME // 4)
        for index in range(self.offset, len(self.candidates)):
            candidate = _project(self.candidates[index], registry)
            size = len(_encode(candidate))
            if page and page_bytes + 1 + size > page_budget:
                break
            if size > frame_budget:
                raise ValueError("MCP script block filter candidate exceeds the frame size limit")
            page_bytes += size + bool(page)
            page.append(candidate)
            self.page_sizes.append(size + 1)  # Include a comma when budgeting result matches.
        self.offset += len(page)
        return page

    def finish(self, request_id, registry):
        result = replace(self.search, complete=self.complete)
        empty_reply = {"op": "reply", "id": request_id, "value": {"result": _project(result, registry)}}
        match_bytes = max(0, self.match_bytes - 1)  # The final match has no trailing comma.
        if len(_encode(empty_reply)) + match_bytes > _MAX_FRAME:
            raise ValueError(_REPLY_FRAME_ERROR)
        self.matches.sort(reverse=True)
        return replace(result, matches=tuple(match for _, _, match in self.matches))


class _RoutedStream:
    def __init__(self, stream: _Stream, fallback):
        self._stream = stream
        self._fallback = fallback

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        if not text:
            return 0
        scope = current_run_scope()
        if scope is None:
            self._fallback.write(text)
        elif scope.run.state == "running":
            # Callbacks can retain the scope after settlement. The run state is
            # published only after cleanup, so settlement output is captured
            # while a terminal record never changes again.
            scope.run.append(self._stream, text)
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        self._fallback.flush()

    def isatty(self):
        return self._fallback.isatty()

    def __getattr__(self, name):
        return getattr(self._fallback, name)


class _RunLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        scope = current_run_scope()
        if scope is None or scope.run.state != "running":
            return
        try:
            scope.run.append("log", self.format(record) + "\n")
        except Exception:
            self.handleError(record)


class _NativeOutputRouter:
    def __init__(self):
        self._stdout = sys.stdout
        self._stderr = sys.stderr
        self.stdout = _RoutedStream("stdout", self._stdout)
        self.stderr = _RoutedStream("stderr", self._stderr)
        self._handler = _RunLogHandler()

    def install(self) -> None:
        sys.stdout = self.stdout
        sys.stderr = self.stderr
        logging.getLogger().addHandler(self._handler)

    def restore(self) -> None:
        logging.getLogger().removeHandler(self._handler)
        if sys.stdout is self.stdout:
            sys.stdout = self._stdout
        if sys.stderr is self.stderr:
            sys.stderr = self._stderr


_NATIVE_OUTPUT_ROUTER: _NativeOutputRouter | None = None
_NATIVE_OUTPUT_USERS = 0


def _acquire_native_output() -> None:
    global _NATIVE_OUTPUT_ROUTER, _NATIVE_OUTPUT_USERS
    if _NATIVE_OUTPUT_ROUTER is None:
        _NATIVE_OUTPUT_ROUTER = _NativeOutputRouter()
        _NATIVE_OUTPUT_ROUTER.install()
    _NATIVE_OUTPUT_USERS += 1


def _release_native_output() -> None:
    global _NATIVE_OUTPUT_ROUTER, _NATIVE_OUTPUT_USERS
    if _NATIVE_OUTPUT_USERS == 0:
        return
    _NATIVE_OUTPUT_USERS -= 1
    if _NATIVE_OUTPUT_USERS == 0 and _NATIVE_OUTPUT_ROUTER is not None:
        _NATIVE_OUTPUT_ROUTER.restore()
        _NATIVE_OUTPUT_ROUTER = None


def _structured_error(error: BaseException, registry) -> _Error:
    try:
        return _reported_error(_error(error, registry))
    except BaseException:
        try:
            message = str(error)
        except BaseException:
            message = type(error).__name__
        return {"error_type": type(error).__name__, "message": message}


_LOGGER = logging.getLogger(__name__)


class _Run:
    def __init__(self, bot: "Bot", *, mode: _ScriptMode, source: str | bytes, filename: str,
                 arguments, workspace: Path):
        self.id = uuid4().hex
        self.mode = mode
        self.bot: Bot | None = bot
        self.source = source
        self.filename = filename
        self.arguments = arguments
        self.workspace = workspace
        self.state: _State = "running"
        self.stop_reason: _StopReason | None = None
        self._settling = False
        self.error: _Error | None = None
        self.result = None
        self.output: deque[tuple[_Stream, str]] = deque(maxlen=_OUTPUT_CHUNKS)
        self.cursor = 0
        self._observation_change: asyncio.Event | None = None
        self.entered = False
        self.started: asyncio.Future[None] | None = None
        self._start_gate: asyncio.Event | None = None
        self.scope: RunSubscriptionScope | None = None
        self._cleanups = []
        if mode == "asyncio":
            self.started = asyncio.get_running_loop().create_future()
            self._start_gate = asyncio.Event()
            coroutine = self._run_native()
        else:
            self.entered = True
            self._actions: dict[int, asyncio.Task] = {}
            self._subscriptions = {}
            self._filters: dict[str, _BlockFilterScan | Generator[
                EntityState, bool | None, EntityState | None]] = {}
            self._outgoing = asyncio.Queue(maxsize=_MAX_OUTGOING_FRAMES)
            self._outgoing_bytes = 0
            self._process = None
            self._pipe = None
            self._writer = None
            self._io = None
            coroutine = self._run_worker()
        self.task = asyncio.create_task(coroutine, name=f"mcp-script-{self.id}")
        self.task.add_done_callback(self._task_done)

    @property
    def stopping(self) -> bool:
        return self.stop_reason is not None

    def _begin_settle(self) -> None:
        if self.state == "running":
            self._settling = True

    def _finalize(self, outcome: Literal["succeeded", "failed"], *, result=None,
                  error: BaseException | None = None) -> None:
        if self.state != "running":
            return
        self._settling = True
        if self.stop_reason is not None:
            self.result = None
            self.error = None
            self.state = "stopped"
        elif outcome == "succeeded" and error is None and self.error is None:
            self.result = result
            self.error = None
            self.state = "succeeded"
        else:
            self.result = None
            if self.error is None:
                if error is None:
                    error = RuntimeError("MCP script ended without a terminal outcome")
                self.error = _structured_error(error, getattr(self.bot, "item_registry", None))
            self.state = "failed"
        self._publish_observation()

    def _task_done(self, task: asyncio.Task) -> None:
        exception = None
        if not task.cancelled():
            try:
                exception = task.exception()
            except BaseException as caught:
                exception = caught
        if self.state != "running":
            return
        error: BaseException
        if task.cancelled():
            error = asyncio.CancelledError("MCP script task was cancelled unexpectedly")
        else:
            error = exception or RuntimeError("MCP script task ended without a terminal outcome")
        self._begin_settle()
        self._finalize("failed", error=error)
        self.bot = None

    def append(self, stream: _Stream, text: str) -> None:
        chunks = (len(text) + _CHUNK_SIZE - 1) // _CHUNK_SIZE
        self.cursor += chunks
        start = max(0, chunks - _OUTPUT_CHUNKS) * _CHUNK_SIZE
        for offset in range(start, len(text), _CHUNK_SIZE):
            self.output.append((stream, text[offset:offset + _CHUNK_SIZE]))
        if chunks:
            self._publish_observation()

    def _publish_observation(self) -> None:
        if self._observation_change is not None:
            changed, self._observation_change = self._observation_change, None
            changed.set()

    async def observe(self, cursor: int, wait_seconds: float) -> _Observation:
        if not 0 <= cursor <= self.cursor:
            raise ValueError("cursor must be between zero and the current script cursor")
        if wait_seconds and cursor == self.cursor and self.state == "running":
            # The cursor check and event selection run without yielding to a publisher.
            if self._observation_change is None:
                self._observation_change = asyncio.Event()
            try:
                async with asyncio.timeout(wait_seconds):
                    await self._observation_change.wait()
            except TimeoutError:
                pass
        floor = self.cursor - len(self.output)
        return {"run_id": self.id, "state": self.state, "cursor": self.cursor, "lost": max(0, floor - cursor),
                "result": self.result, "error": self.error,
                "stop_reason": self.stop_reason if self.state == "stopped" else None,
                "output": [{"stream": stream, "text": text} for index, (stream, text) in enumerate(self.output, floor)
                           if index >= cursor]}

    def request_stop(self, reason: _StopReason) -> None:
        if self.state != "running" or self.stopping or self._settling:
            return
        if reason == "connection_released" and self.bot is not None:
            end = getattr(self.bot, "session_end", None)
            if end is not None:
                reason = end.kind
        self.stop_reason = reason
        if self.mode == "asyncio":
            task = self.task
            if not task.done():
                if task is asyncio.current_task():
                    asyncio.get_running_loop().call_soon(task.cancel)
                else:
                    task.cancel()
        else:
            self._kill_worker()
            self._cancel_actions()

    def _cancel_actions(self):
        for action in self._actions.values():
            if not action.cancelling():
                action.cancel()

    def _kill_worker(self):
        if self.mode == "worker" and self._process is not None and self._process.is_alive():
            # A worker can catch or ignore POSIX SIGTERM. Kill before waiting
            # for the peer to close the pipe or for the writer to drain.
            self._process.kill()

    def _signal_started(self) -> None:
        if self.started is not None and not self.started.done():
            self.started.set_result(None)

    async def _run_native(self) -> None:
        scope = None
        failure = None
        result = None
        succeeded = False
        try:
            self.entered = True
            scope = RunSubscriptionScope(self)
            self.scope = scope
            with scope.active():
                self._signal_started()
                try:
                    if self._start_gate is None:
                        raise RuntimeError("MCP script start gate is unavailable")
                    await self._start_gate.wait()
                    if self.stopping:
                        raise asyncio.CancelledError()
                    result = await self._execute_native()
                    await asyncio.sleep(0)
                    task = asyncio.current_task()
                    if not self.stopping and task is not None and task.cancelling():
                        raise asyncio.CancelledError("MCP script was cancelled unexpectedly")
                    succeeded = True
                except BaseException as error:
                    failure = error
                    if not self.stopping:
                        _LOGGER.error("MCP script %s failed", self.id, exc_info=True)
                self._begin_settle()
                cleanup_error = await self._settle_native(scope)
                if failure is None:
                    failure = cleanup_error
                if failure is not None:
                    succeeded = False
                self._finalize("succeeded" if succeeded else "failed",
                               result=result if succeeded else None, error=failure)
        except BaseException as error:
            if self.state == "running":
                self._begin_settle()
                cleanup_error = None
                if scope is not None:
                    try:
                        cleanup_error = await self._settle_native(scope)
                    except BaseException as cleanup_failure:
                        cleanup_error = cleanup_failure
                failure = failure if failure is not None else error
                if failure is None:
                    failure = cleanup_error
                self._finalize("failed", error=failure)
        finally:
            if self.state == "running":
                self._begin_settle()
                self._finalize("failed", error=RuntimeError("MCP script ended without a terminal outcome"))
            self.bot = None

    async def _execute_native(self):
        def defer_cleanup(callback):
            if not callable(callback):
                raise TypeError("expected a cleanup callable")
            self._cleanups.append(callback)

        def subscribe(register, callback, /, *args, **kwargs):
            return register(callback, *args, **kwargs)

        namespace = {
            "__name__": "__endpilot_script__",
            "__file__": self.filename,
            "defer_cleanup": defer_cleanup,
            "subscribe": subscribe,
        }
        exec(compile(self.source, self.filename, "exec", dont_inherit=True), namespace)
        main = namespace.get("main")
        if not inspect.iscoroutinefunction(main):
            raise TypeError("script must define async main(bot, ...)")
        if self.bot is None:
            raise RuntimeError("the script Bot is no longer available")
        if self.arguments is None:
            result = await main(self.bot)
        elif isinstance(self.arguments, list):
            result = await main(self.bot, *self.arguments)
        else:
            result = await main(self.bot, **self.arguments)
        return self._project_native_result(result)

    def _project_native_result(self, value):
        projected = _project(value, getattr(self.bot, "item_registry", None))
        json.dumps(projected, allow_nan=False)
        return projected

    async def _settle_native(self, scope: RunSubscriptionScope):
        first_error = None
        try:
            scope.close()
        except BaseException as error:
            first_error = error
        await self._drain_tagged_tasks(scope)
        while self._cleanups:
            try:
                cleanup = self._cleanups.pop()()
                if inspect.isawaitable(cleanup):
                    await cleanup
            except BaseException as error:
                if first_error is None:
                    first_error = error
        await self._drain_tagged_tasks(scope)
        return first_error

    @staticmethod
    async def _drain_tagged_tasks(scope: RunSubscriptionScope) -> None:
        current = asyncio.current_task()
        tagged = [task for task in asyncio.all_tasks()
                  if task is not current and task.get_context().get(RUN_SCOPE) is scope]
        for task in tagged:
            if not task.cancelling():
                task.cancel()
        if tagged:
            await asyncio.gather(*tagged, return_exceptions=True)

    def _fail(self, error):
        if self.error is None and not self.stopping:
            self.error = _structured_error(error, getattr(self.bot, "item_registry", None))
        self._kill_worker()

    def _send(self, frame):
        if self.stopping or self._settling or self.error is not None:
            return
        try:
            data = _encode(frame)
        except (TypeError, ValueError, RecursionError):
            if frame["op"] != "reply":
                raise
            # Settle the originating request even when its value or error details
            # cannot travel across the worker pipe.
            data = _encode({"op": "reply", "id": frame["id"], "error": {
                "type": "ValueError", "message": _REPLY_FRAME_ERROR,
            }})
        if self._outgoing.full() or self._outgoing_bytes + len(data) > _MAX_FRAME:
            self._fail(RuntimeError("MCP script worker is not consuming Bot replies or notifications"))
            return
        self._outgoing.put_nowait(data)
        self._outgoing_bytes += len(data)

    async def _write(self):
        loop = asyncio.get_running_loop()
        try:
            while (data := await self._outgoing.get()) is not None:
                self._outgoing_bytes -= len(data)
                # The worker can be stuck in arbitrary Python. A full pipe must
                # never block the resident event loop, including SDK callbacks.
                await loop.run_in_executor(self._io, self._pipe.send_bytes, data)
        except (OSError, EOFError):
            # The reader determines exit status and drains worker output.
            return

    def _notify(self, request_id, *values):
        try:
            if not self.stopping and not self._settling and self.error is None:
                registry = getattr(self.bot, "item_registry", None)
                self._send({"op": "event", "id": request_id, "args": [_project(value, registry) for value in values]})
        except (TypeError, ValueError, RecursionError) as error:
            self._fail(error)

    def _start_filter(self, name, member, bound, request_id):
        if len(self._filters) >= _MAX_FILTER_SCANS:
            raise RuntimeError("too many active MCP script filters")
        if _FILTER_PARAMETERS[name] == "predicate":
            retained = sum(len(scan.candidates) for scan in self._filters.values() if isinstance(scan, _BlockFilterScan))
            scan = _BlockFilterScan(name, member, bound, _MAX_BLOCK_FILTER_CANDIDATES - retained)
        else:
            entities, movement = self.bot._entities, self.bot._movement
            if entities is None or movement is None:
                # The public methods have different behavior before joining.
                return {"result": member(*bound.args, **bound.kwargs)}
            scan = entities._nearest_entity_scan(
                movement.observed_feet_position, players_only=name == "nearest_player",
                max_candidates=_MAX_ENTITY_FILTER_CANDIDATES,
            )
        return self._filter_page(uuid4().hex, scan, [], request_id, starting=True)

    def _filter_page(self, token, scan, decisions, request_id, *, starting=False):
        registry = getattr(self.bot, "item_registry", None)
        page = {"token": token, "items": []}
        reply = {"op": "reply", "id": request_id, "value": page}
        if isinstance(scan, _BlockFilterScan):
            items = scan.advance(decisions, registry, _MAX_FRAME - len(_encode(reply)))
            if items is None:
                return {"result": _project(scan.finish(request_id, registry), registry)}
            page["items"] = items
        else:
            if not starting and (len(decisions) != 1 or type(decisions[0]) is not bool):
                raise TypeError("expected one boolean decision for the entity")
            try:
                candidate = scan.send(None if starting else decisions[0])
            except StopIteration as finished:
                return {"result": _project(finished.value, registry)}
            page["items"] = [_project(candidate, registry)]
            _encode(reply)
        # The continuation is retained only once a page can be sent.
        self._filters[token] = scan
        return page

    async def _perform(self, frame, request_id):
        if self.stopping or self._settling or self.error is not None:
            return
        op, name = frame["op"], frame.get("name", "")
        args, kwargs = frame.get("args", []), frame.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict) or not isinstance(name, str):
            raise TypeError("invalid Bot request arguments")
        if op == "unsubscribe":
            if len(args) != 1 or type(args[0]) is not int or kwargs:
                raise TypeError("unsubscribe needs a subscription ID")
            unsubscribe = self._subscriptions.pop(args[0], None)
            if unsubscribe is not None:
                unsubscribe()
            return
        if op == "filter_close":
            if len(args) != 1 or not isinstance(args[0], str) or name or kwargs:
                raise TypeError("filter_close needs a filter token")
            self._filters.pop(args[0], None)
            return
        if op == "filter_next":
            if len(args) != 2 or not isinstance(args[0], str) or name or kwargs:
                raise TypeError("filter_next needs a filter token and decisions")
            token, decisions = args
            scan = self._filters.pop(token, None)
            if scan is None:
                raise ValueError("unknown or expired MCP script filter token")
            if not isinstance(decisions, list):
                raise TypeError("expected a list of filter decisions")
            return self._filter_page(token, scan, decisions, request_id)

        kind = _member_kind(self.bot, name)
        if not ((op == "get" and kind == "property") or (op == "call" and kind in {"sync", "async"})
                or (op == "subscribe" and kind == "subscribe") or (op == "filter_start" and name in _FILTER_PARAMETERS)):
            raise AttributeError(f"{name!r} is unavailable through the MCP script Bot")
        if op == "get" and (args or kwargs):
            raise TypeError("Bot properties take no arguments")
        transfer = _RANGE_TRANSFERS.get(name)
        if name == "equip_creative_offhand_by_name":
            member = partial(_equip_creative_offhand_by_name, self.bot)
        elif name == "equip_creative_armor_by_name":
            member = partial(_equip_creative_armor_by_name, self.bot)
        else:
            member = getattr(self.bot, name) if transfer is None else partial(transfer, self.bot)
        if op == "get":
            return _snapshot(name, member, getattr(self.bot, "item_registry", None))
        if op == "subscribe":
            if len(self._subscriptions) >= _MAX_PENDING:
                raise RuntimeError("too many MCP script subscriptions")

            def callback(*values):
                self._notify(request_id, *values)

            bound = _bind(member, [callback, *args], kwargs)
            self._subscriptions[request_id] = member(*bound.args, **bound.kwargs)
            return

        bound = _bind(member, args, kwargs, allow_storage=name in _COLLECTION_STORAGE_CALLS,
                      allow_terrain_columns=name == "wait_for_terrain_coverage",
                      allow_slot_range=name in _WINDOW_TRANSFERS)
        if op == "filter_start":
            return self._start_filter(name, member, bound, request_id)
        value = member(*bound.args, **bound.kwargs)
        if kind == "async":
            value = await value
        return _snapshot(name, value, getattr(self.bot, "item_registry", None))

    def _dispatch(self, frame):
        key = frame.get("id")
        if type(key) is not int or key < 0:
            raise ValueError("invalid MCP script request ID")
        if frame["op"] == "cancel":
            action = self._actions.get(key)
            if action is not None and not action.cancelling():
                action.cancel()
        elif key in self._actions or key in self._subscriptions or len(self._actions) >= _MAX_PENDING:
            raise ValueError("duplicate or excessive MCP script requests")
        else:
            self._actions[key] = action = asyncio.create_task(self._perform(frame, key))

            def settled(task):
                self._actions.pop(key, None)
                try:
                    # The finished task retains the SDK's CancelledError
                    # and any partial observations attached during cleanup.
                    try:
                        response = {"value": task.result()}
                    except (Exception, asyncio.CancelledError) as error:
                        if self.stopping or self._settling or self.error is not None:
                            return
                        response = {"error": _error(error, getattr(self.bot, "item_registry", None))}
                    self._send({"op": "reply", "id": key, **response})
                except Exception as error:
                    self._fail(error)

            action.add_done_callback(settled)

    def _spawn(self, source, filename, args, workspace):
        from ._mcp_script_worker import worker_main

        spawn = multiprocessing.get_context("spawn")
        pipe, child = spawn.Pipe()
        process = spawn.Process(target=worker_main, args=(child, source, filename, args, str(workspace)),
                                name=f"endpilot-mcp-script-{self.id}")
        try:
            process.start()
        except BaseException:
            pipe.close()
            raise
        finally:
            child.close()
        return process, pipe

    async def _run_worker(self):
        finished = False
        try:
            # An eager factory must also return the run ID before spawning.
            await asyncio.sleep(0)
            if self.stopping:
                return
            loop = asyncio.get_running_loop()
            startup = loop.run_in_executor(
                None, self._spawn, self.source, self.filename, self.arguments, self.workspace)
            try:
                self._process, self._pipe = await asyncio.shield(startup)
            except asyncio.CancelledError:
                self._process, self._pipe = await startup
                raise
            if self.stopping:
                return
            # A reader parked for each run cannot exhaust the host's default
            # executor or prevent its dedicated writer from making progress.
            self._io = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-script-io")
            self._writer = asyncio.create_task(self._write())
            while True:
                frame = await loop.run_in_executor(self._io, _read, self._pipe)
                op = frame.get("op")
                if op == "output":
                    stream, text = frame.get("stream"), frame.get("text")
                    if stream not in ("stdout", "stderr", "log") or not isinstance(text, str):
                        raise ValueError("invalid MCP script output message")
                    self.append(stream, text)
                elif self.stopping or self.error is not None:
                    continue
                elif op in ("get", "call", "subscribe", "unsubscribe", "cancel",
                            "filter_start", "filter_next", "filter_close"):
                    self._dispatch(frame)
                elif op == "result" and "value" in frame:
                    self.result = frame["value"]
                    finished = True
                    break
                elif op == "error" and isinstance(frame.get("error"), dict):
                    self.error = _reported_error(frame["error"])
                    break
                else:
                    raise ValueError("invalid MCP script message")
        except (EOFError, BrokenPipeError):
            self._fail(RuntimeError("MCP script worker exited without a result"))
        except Exception as error:
            self._fail(error)
        finally:
            self._begin_settle()
            try:
                await self._release_worker()
            except BaseException as error:
                self._fail(error)
            outcome = "succeeded" if finished and self.error is None else "failed"
            self._finalize(outcome, result=self.result if outcome == "succeeded" else None)
            self.bot = None

    async def _release_worker(self):
        self._kill_worker()
        self._filters.clear()
        for unsubscribe in self._subscriptions.values():
            try:
                unsubscribe()
            except Exception as error:
                self._fail(error)
        self._subscriptions.clear()
        actions = tuple(self._actions.values())
        self._cancel_actions()
        self._actions.clear()
        if self._process is not None:
            await asyncio.to_thread(self._process.join)
            self._process.close()
            self._process = None
        if self._writer is not None:
            while not self._outgoing.empty():
                self._outgoing.get_nowait()
            self._outgoing.put_nowait(None)
            await self._writer
        if self._pipe is not None:
            self._pipe.close()
        if self._io is not None:
            self._io.shutdown(wait=True)
        if actions:
            await asyncio.gather(*actions, return_exceptions=True)


class MCPScripts:
    def __init__(self, player: "MCPPlayer"):
        self._player = player
        self._workspace = Path.cwd().resolve()
        self._runs: dict[str, _Run] = {}
        self._starting: set[_Run] = set()
        self._closing = False
        self._native_output = False

    def register(self, server: "MCPServer") -> None:
        from pydantic import Field

        async def observe_script(
            run_id: str,
            cursor: int = 0,
            wait_seconds: Annotated[float, Field(strict=True, ge=0, le=_MAX_OBSERVE_WAIT)] = 0,
        ) -> _Observation:
            return await self.observe_script(run_id, cursor, wait_seconds)

        server.tool()(self.run_script)
        server.tool(description=self.observe_script.__doc__)(observe_script)
        server.tool()(self.stop_script)

    async def run_script(
        self,
        code: str | None = None,
        path: str | None = None,
        mode: Literal["asyncio", "worker"] = "asyncio",
        args: list[Any] | dict[str, Any] | None = None,
    ) -> _Started:
        """Start async main(bot, ...) on the resident loop or in a worker.

        Provide code or a Python path under the server's working directory.
        A list passes positional arguments and a mapping passes keyword arguments.
        Native mode passes the actual Bot and arguments directly. Worker mode uses
        an isolated process, a Bot proxy and a JSON boundary for arguments/results.
        Private members, credentials, native handles and values that cannot be
        serialized are unavailable in worker mode.
        """
        if (code is None) == (path is None):
            raise ValueError("provide exactly one of code or path")
        if mode not in ("asyncio", "worker"):
            raise ValueError("mode must be 'asyncio' or 'worker'")
        if self._closing:
            raise RuntimeError("the player connection is closing")
        if code is not None:
            if not isinstance(code, str):
                raise ValueError("code must be text")
            source = code
            filename = "<endpilot script>"
            source_size = len(code.encode("utf-8"))
        else:
            script = (self._workspace / path).resolve(strict=True)
            if not script.is_relative_to(self._workspace) or not script.is_file():
                raise ValueError("script path must be a file under the workspace")
            with script.open("rb") as stream:
                source = stream.read(_MAX_SOURCE + 1)
            filename = str(script)
            source_size = len(source)
        if source_size > _MAX_SOURCE:
            raise ValueError("script exceeds the source size limit")
        if args is not None and not isinstance(args, (list, dict)):
            raise ValueError("args must be a list or mapping")
        bot = self._player.connected_bot()
        if mode == "asyncio":
            bot_loop = getattr(self._player, "_bot_loop", None)
            if bot_loop is None or bot_loop is not asyncio.get_running_loop():
                raise RuntimeError("native scripts must run on the Bot's event loop")
        arguments = args if mode == "asyncio" else json.loads(json.dumps(args, allow_nan=False))
        while len(self._runs) + len(self._starting) >= _MAX_RUNS:
            oldest = next((run.id for run in self._runs.values() if run.state != "running"), None)
            if oldest is None:
                raise RuntimeError("too many active script runs")
            del self._runs[oldest]

        installed_output = False
        if mode == "asyncio" and not self._native_output:
            _acquire_native_output()
            self._native_output = True
            installed_output = True
        try:
            run = _Run(
                bot,
                mode=mode,
                source=source,
                filename=filename,
                arguments=arguments,
                workspace=self._workspace,
            )
        except BaseException:
            if installed_output:
                _release_native_output()
                self._native_output = False
            raise
        if mode == "asyncio":
            self._starting.add(run)
            try:
                await self._start_native(run)
            except BaseException:
                self._starting.discard(run)
                if run.state == "running":
                    await self._abort_unpublished(run)
                raise
        else:
            self._runs[run.id] = run
        return {"run_id": run.id}

    async def _start_native(self, run: _Run) -> None:
        if run.started is None or run._start_gate is None:
            raise RuntimeError("native script startup state is unavailable")
        try:
            done, _ = await asyncio.wait((run.task, run.started), return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            await self._abort_unpublished(run)
            raise
        if run.started in done and not run.task.done() and run.state == "running":
            self._runs[run.id] = run
            self._starting.discard(run)
            run._start_gate.set()
            return
        await asyncio.gather(run.task, return_exceptions=True)
        if run.state == "running":
            run._begin_settle()
            if run.task.cancelled():
                error: BaseException = asyncio.CancelledError("MCP script was cancelled during startup")
            else:
                try:
                    error = run.task.exception() or RuntimeError("MCP script ended during startup")
                except BaseException as caught:
                    error = caught
            run._finalize("failed", error=error)
        detail = run.error.get("message") if run.error is not None else None
        message = "MCP script failed during startup"
        if run.state == "stopped":
            message = "MCP script was stopped during startup"
        elif detail:
            message = f"MCP script failed during startup: {detail}"
        raise RuntimeError(message)

    async def _abort_unpublished(self, run: _Run) -> None:
        if run.state == "running" and not run.task.done():
            run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        if run.state == "running":
            run._begin_settle()
            run._finalize("failed", error=asyncio.CancelledError("MCP script startup was cancelled"))
        run.bot = None

    def _get(self, run_id: str) -> _Run:
        try:
            return self._runs[run_id]
        except KeyError:
            raise ValueError("unknown or expired script run ID") from None

    async def observe_script(self, run_id: str, cursor: int = 0, wait_seconds: float = 0) -> _Observation:
        """Read output after a cursor, counting expired chunks in lost.

        A host-stopped script reports stop_reason after cleanup completes. This is
        requested for stop_script, the session end's kind after disconnection, or
        connection_released when MCP releases a live connection.
        Set wait_seconds between 0 and 30 to wait at the current cursor for output
        or script completion. The default of zero returns immediately.
        """
        if type(wait_seconds) not in (int, float) or not 0 <= wait_seconds <= _MAX_OBSERVE_WAIT:
            raise ValueError("wait_seconds must be finite and between 0 and 30 seconds")
        return await self._get(run_id).observe(cursor, wait_seconds)

    async def stop_script(self, run_id: str) -> _Status:
        """Stop a native script cooperatively or kill and join a worker script.

        Native cleanup runs tagged child tasks and deferred cleanups before the
        stopped state is published. Worker termination can interrupt finally
        blocks and callbacks.
        """
        run = self._get(run_id)
        run.request_stop("requested")
        await asyncio.shield(run.task)
        if run.state == "running":
            run._begin_settle()
            run._finalize("failed", error=RuntimeError("MCP script task ended without a terminal outcome"))
        return {"run_id": run.id, "state": run.state}

    async def close(self) -> None:
        """Release all scripts before the current Bot is transferred or closed."""
        self._closing = True
        try:
            active = tuple(dict.fromkeys((*self._starting, *(run for run in self._runs.values()
                                                         if run.state == "running"))))
            for run in active:
                run.request_stop("connection_released")
            if active:
                await asyncio.wait(tuple(run.task for run in active))
            for run in active:
                if run.state == "running" and run.task.done():
                    run._task_done(run.task)
            self._starting.difference_update(active)
        finally:
            idle = not self._starting and not any(
                run.state == "running" for run in self._runs.values())
            if idle:
                self._closing = False
                if self._native_output:
                    _release_native_output()
                    self._native_output = False
