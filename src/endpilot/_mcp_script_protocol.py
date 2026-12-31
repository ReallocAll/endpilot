"""Wire limits, member dispatch and message codecs shared by both MCP script peers."""

import inspect
import json

from . import navigation
from .beds import SleepRejected
from .blocks import ColumnCoverageInvalidated, MiningFaceUnavailable
from .collection import BlockCollectionBatch, CountedBlockCollection, MixedCollectionBatch
from .placement import BoatPlacementResult, EntityPlacementResult, PlacementResult
from .range_transfer import (
    RangeTransferResult, transfer_container_range, transfer_inventory_range, transfer_item, transfer_range,
)
from .trading import TradeManyResult


_MAX_FRAME = 2 * 1024 * 1024
_MAX_OUTGOING_FRAMES = 64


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
_WINDOW_TRANSFERS = ("move_inventory_stack", "quick_move_window_slot", "distribute_cursor", "collect_to_cursor")
_COLLECTION_STORAGE_CALLS = frozenset({"collect_targets", "collect_by_count", "collect_vein_by_count"})
_SPECIAL_MEMBERS = dict.fromkeys(("equip_creative_armor_by_name", "equip_creative_offhand_by_name"), "async")

# All public Client members are exposed to scripts. The worker and host inspect
# the Client class for the member kind, so no hard-coded capability list is needed.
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


_INPUT_RECORDS = {cls.__name__: cls for cls in (
    navigation.FootGoal, navigation.BoxGoal, navigation.XZGoal, navigation.NearXZGoal, navigation.YGoal, navigation.NearGoal,
    navigation.BlockFaceGoal, navigation.BlockInteractionGoal, navigation.BlockPlacementGoal,
    navigation.EntityNearGoal, navigation.EntityVisibilityGoal, navigation.AnyGoal, navigation.AllGoal,
    navigation.NavigationRules, navigation.NavigationCosts, navigation.BlockRef,
)}


_FILTER_PARAMETERS = dict.fromkeys(("find_block", "find_blocks"), "predicate") | {
    "nearest_entity": "match", "nearest_player": "match",
}
_NATIVE_SLOT_MAPS = frozenset({
    "inventory_slots", "armor_slots", "container_slots", "wait_for_container_slots", "enchanting_slots",
})
_SLOT_MAPS = _NATIVE_SLOT_MAPS | {"crafting_slots"}


_ERROR_FIELDS = {SleepRejected: "translation_key", ColumnCoverageInvalidated: "reason", MiningFaceUnavailable: "status"}
_ERROR_PROGRESS = {"collection_progress": (BlockCollectionBatch, CountedBlockCollection, MixedCollectionBatch),
                   "placement_progress": (PlacementResult, EntityPlacementResult, BoatPlacementResult),
                   "transfer_progress": (RangeTransferResult,),
                   "trade_progress": (TradeManyResult,)}


def _tuples(value):
    if isinstance(value, list):
        return tuple(_tuples(item) for item in value)
    if isinstance(value, dict) and "$endpilot" in value:
        raise TypeError("unsupported SDK input record")
    return value


def _encode(frame, *, default=None):
    data = json.dumps(frame, allow_nan=False, default=default, separators=(",", ":")).encode("utf-8")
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
