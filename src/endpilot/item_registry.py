"""Session item names and versioned vanilla stack capacities."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
import json
from types import MappingProxyType

from .data.v2225.stack_limits import STACK_LIMITS as _STACK_LIMITS_2225
from .protocol import _registry_protocol


@cache
def _items_2259():
    rows = json.loads(files("endpilot").joinpath("data", "v2259", "items.json").read_bytes())
    return {name:(item_id,capacity,armor) for name,item_id,capacity,armor in rows}


@cache
def _item_delta(family: int):
    data = files("endpilot").joinpath("data")
    path = data.joinpath(f"v{family}", "item-delta.json")
    if not path.is_file():
        return None
    delta = json.loads(path.read_bytes())
    base = json.loads(data.joinpath("v2259", "manifest.json").read_bytes())
    if delta["upstream"]["game"]["protocol"] != family or delta["base_tree"] != base["source_tree"]:
        raise ValueError("item registry source mismatch")
    return delta


@cache
def _family_items(family: int):
    if family == 2259:
        return _items_2259()
    delta = _item_delta(family)
    if delta is None:
        return None
    removed = set(delta["removed"])
    items = {name: row for name, row in _items_2259().items() if name not in removed}
    items.update({name: (item_id, capacity, armor) for name, item_id, capacity, armor in delta["items"]})
    if len(items) != delta["counts"]["items"] or len({row[0] for row in items.values()}) != len(items):
        raise ValueError("invalid item registry delta")
    return items


def _matches_vanilla_item_registry(protocol: int, item_names: Mapping[int, str]) -> bool:
    """Require the complete advertised ID map before applying pinned vanilla metadata."""
    items = _family_items(_registry_protocol(protocol))
    return items is not None and dict(item_names) == {row[0]: name for name, row in items.items()}


# The 1.21.90 BDS registry predates this disc. Resolve only name-based facts
# from the 1.21.95 export. Numeric IDs still come exclusively from the server.
_LATER_DISC = "minecraft:music_disc_lava_chicken"


def _matches_recipe_item_names(protocol: int, item_names: Mapping[int, str]) -> bool:
    """Tags reference identifiers. The server may renumber the same items between builds."""
    limits = _stack_limits(_registry_protocol(protocol))
    return limits is not None and len(limits) == len(item_names) and limits.keys() == set(item_names.values())


def _matches_2259_item_registry(item_names: Mapping[int, str]) -> bool:
    return _matches_vanilla_item_registry(2259, item_names)


@cache
def _stack_limits(family: int):
    if family == 859:
        return _stack_limits(860) if _stack_limits(844) == _stack_limits(860) else None
    if family == 818:
        return MappingProxyType({name: size for name, size in _stack_limits(819).items() if name != _LATER_DISC})
    items = _family_items(family)
    return None if items is None else MappingProxyType({name: row[1] for name, row in items.items()})


def vanilla_item_stack_limits(protocol: int = 2225) -> Mapping[str, int]:
    """Return a read-only snapshot of vanilla capacities by exact namespaced item name."""
    if type(protocol) is int:
        if protocol == 2225:
            return MappingProxyType(_STACK_LIMITS_2225.copy())
        if (limits := _stack_limits(_registry_protocol(protocol))) is not None:
            return limits
    raise ValueError(f"unsupported vanilla item stack limit protocol {protocol!r}")


@cache
def _item_recipe_tags(family: int) -> dict[str, frozenset[str]]:
    data = files("endpilot").joinpath("data")
    if family == 859:
        before, after = _item_recipe_tags(844), _item_recipe_tags(860)
        return after if before == after else {}
    if family == 818:
        return {tag: members - {_LATER_DISC} for tag, members in _item_recipe_tags(819).items()}
    if family in (2225, 2259):
        tags = json.loads(data.joinpath(f"v{family}", "recipe-tags.json").read_bytes())
    else:
        delta = _item_delta(family)
        if delta is None:
            return {}
        base = json.loads(data.joinpath("v2259", "recipe-tags.json").read_bytes())
        removed = set(delta["removed_tags"])
        tags = {tag: members for tag, members in base.items() if tag not in removed}
        tags.update(delta["tags"])
        items = _family_items(family)
        if len(tags) != delta["counts"]["tags"] or any(
            name not in items for members in tags.values() for name in members
        ):
            raise ValueError("invalid recipe tag delta")
    return {tag: frozenset(members) for tag, members in tags.items()}


@dataclass(frozen=True, slots=True)
class ItemRegistrySnapshot:
    """An independent snapshot of a server's item registry."""

    by_id: Mapping[int, str]

    def __post_init__(self):
        object.__setattr__(self, "by_id", MappingProxyType(dict(self.by_id)))

    def name_for_id(self, item_id: int) -> str | None:
        """Return the exact name advertised for an item ID."""
        return self.by_id.get(item_id)

    def id_for_name(self, name: str) -> int | None:
        """Return the first ID with this exact name in registry order."""
        return next((item_id for item_id, registered in self.by_id.items() if registered == name), None)
