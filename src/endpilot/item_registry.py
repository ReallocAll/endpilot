"""Session item names and versioned vanilla stack capacities."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
import json
from types import MappingProxyType

from .data.v2225.stack_limits import STACK_LIMITS as _STACK_LIMITS_2225


@cache
def _items_2259():
    rows = json.loads(files("endpilot").joinpath("data", "v2259", "items.json").read_bytes())
    return {name:(item_id,capacity,armor) for name,item_id,capacity,armor in rows}


def _matches_2259_item_registry(item_names: Mapping[int, str]) -> bool:
    """Check the observed registry before using the pinned 2259 recipe tags."""
    return dict(item_names) == {row[0]: name for name, row in _items_2259().items()}


@cache
def _stack_limits_2259():
    return MappingProxyType({name:row[1] for name,row in _items_2259().items()})


def vanilla_item_stack_limits(protocol: int = 2225) -> Mapping[str, int]:
    """Return a read-only snapshot of vanilla capacities by exact namespaced item name."""
    if type(protocol) is not int or protocol not in (2225,2259):
        raise ValueError(f"unsupported vanilla item stack limit protocol {protocol!r}")
    if protocol==2259:
        return _stack_limits_2259()
    return MappingProxyType(_STACK_LIMITS_2225.copy())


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
