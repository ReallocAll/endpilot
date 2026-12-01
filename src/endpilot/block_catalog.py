"""Versioned vanilla block properties independent of a live session."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
import json
from types import MappingProxyType

from .block_data import _state_lookup


@dataclass(frozen=True, slots=True)
class VanillaBlockToolProperties:
    """Unmodified speed relative to bare hands and ordinary drop eligibility."""

    speed_multiplier: float
    qualifies_for_drops: bool | None


@dataclass(frozen=True, slots=True)
class VanillaBlock:
    """A namespaced vanilla block and its raw palette hardness."""

    name: str
    hardness: float
    _tools: Mapping[str, VanillaBlockToolProperties] = field(repr=False, hash=False)

    def tool_properties(self, item_name: str) -> VanillaBlockToolProperties | None:
        """Look up a measured unenchanted tool by its namespaced item name.

        Return None for items outside the measured tool set and blocks without
        a mining rule. Unknown drop eligibility is represented in the result.
        """
        return self._tools.get(item_name)


@cache
def _blocks_2225() -> Mapping[str, VanillaBlock]:
    data = json.loads(files("endpilot").joinpath("data", "v2225", "harvest.json").read_bytes())
    metadata = data["block_catalog"]
    tools = metadata["tools"]
    unknown_qualification = set(metadata["unknown_qualification"])
    profiles = {}
    blocks = {}
    for (last, name), hardness in zip(data["block_names"], metadata["hardness"], strict=True):
        # Every state of this name shares a rule ID.
        _, rule_id = data["palette"][last]
        known = name not in unknown_qualification
        profile = rule_id, known
        if profile not in profiles:
            rule = data["rules"][rule_id]
            properties = {}
            if rule is not None:
                required, speeds = rule
                required = None if required is None else frozenset(required)
                properties = {
                    tool: VanillaBlockToolProperties(
                        float(speeds.get(tool, 1.0)),
                        (required is None or tool in required) if known else None,
                    )
                    for tool in tools
                }
            profiles[profile] = MappingProxyType(properties)
        blocks[name] = VanillaBlock(name, float(hardness), profiles[profile])
    return MappingProxyType(blocks)


def _check_protocol(protocol: int) -> None:
    if type(protocol) is not int or protocol != 2225:
        raise ValueError(f"unsupported vanilla block protocol {protocol!r}")


def vanilla_blocks(protocol: int = 2225) -> Mapping[str, VanillaBlock]:
    """Return the read-only vanilla catalog by namespaced block name."""
    _check_protocol(protocol)
    return _blocks_2225()


@cache
def _block_drops_2225():
    data = json.loads(files("endpilot").joinpath("data", "v2225", "block-drops.json").read_bytes())
    columns = {tool: column for column, tool in enumerate(data["tools"])}
    profiles = data["profiles"]
    return columns, {block: ((item,), profiles[profile]) for block, (item, profile) in data["blocks"].items()}


def vanilla_block_drops(
    name: str, states: Mapping[str, int | str], *, tool: str | None = None, protocol: int = 2225,
) -> tuple[str, ...] | None:
    """Return the known possible item names from one ordinary survival block break.

    Use a full block name and its exact state properties. Omit the tool for
    bare hands or pass a full unenchanted tool name. An empty tuple means
    no item can drop. Unknown or unsupported inputs return None.
    """
    _check_protocol(protocol)
    if type(name) is not str or (tool is not None and type(tool) is not str) or not isinstance(states, Mapping):
        return None
    wheat = name == "minecraft:wheat"
    columns, blocks = _block_drops_2225()
    column, fact = columns.get(tool), blocks.get(name)
    if column is None or (fact is None and not wheat):
        return None

    _, layout = _state_lookup()[1][name]
    if len(states) != len(layout):
        return None
    wheat_growth = None
    for key, kind, values in layout:
        value = states.get(key)
        if kind == "byte":
            valid_type = type(value) in (bool, int)
        else:
            valid_type = type(value) is (str if kind == "string" else int)
        if not valid_type or value not in values:
            return None
        if wheat and key == "growth":
            wheat_growth = value

    if wheat:
        if wheat_growth == 7:
            return ("minecraft:wheat", "minecraft:wheat_seeds")
        return ("minecraft:wheat_seeds",)

    items, profile = fact
    status = profile[column]
    # Only an observed item or a confirmed ineligible tool resolves the query.
    if status == "D":
        return items
    return () if status == "I" else None
