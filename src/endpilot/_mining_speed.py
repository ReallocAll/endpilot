"""Observed tool strength and mining time shared by harvesting and route pricing."""

from .block_data import MiningRule
from .item_user_data import read_item_user_data


def _efficiency_bonus(user_data: bytes, efficiency_id: int) -> int:
    try:
        enchantments = read_item_user_data(user_data).get("ench")
    except ValueError:
        return 0
    if isinstance(enchantments, list):
        for entry in enchantments:
            if isinstance(entry, dict) and type(entry.get("id")) is int and entry["id"] == efficiency_id:
                level = entry.get("lvl")
                if type(level) is int and 1 <= level <= 5:
                    return level**2 + 1
    return 0


def _efficiency_applies(item_name: str, base_speed: float) -> bool:
    return base_speed > 1 and (item_name == "minecraft:shears" or item_name.endswith(("_pickaxe", "_axe", "_shovel", "_hoe")))


def _tool_speed(rule: MiningRule, name: str, item, efficiency_id: int) -> float:
    """Relative break speed for ranking observed stacks, before player effects."""
    speed = rule.speeds.get(name, 1.0)
    if _efficiency_applies(name, speed) and item.user_data_buffer:
        speed += _efficiency_bonus(bytes(item.user_data_buffer), efficiency_id)
    return speed


def _mining_duration(hardness, speed, qualifies):
    return hardness * (30 if qualifies else 100) / speed


def _ordinary_efficiency_bonus(user_data: bytes, efficiency_id: int, *, unbreaking_id: int | None = None) -> int | None:
    if len(user_data) < 10:
        return None
    try:
        nbt_data = read_item_user_data(user_data, _strict_enchantments=True)
    except ValueError:
        return None
    if nbt_data.keys() - {"ench", "Damage"}:
        return None
    enchants = nbt_data.get("ench", [])
    if not enchants:
        return 0
    if len(enchants) == 1:
        efficiency, = enchants
    elif len(enchants) == 2 and unbreaking_id is not None:
        efficiency, unbreaking = enchants
        if efficiency["id"] == unbreaking_id:
            efficiency, unbreaking = unbreaking, efficiency
        if (unbreaking["id"] != unbreaking_id or not 1 <= unbreaking["lvl"] <= 3
                or any(entry.keys() != {"id", "lvl"} for entry in enchants)):
            return None
    else:
        return None
    level = efficiency["lvl"]
    return level**2 + 1 if efficiency["id"] == efficiency_id and 1 <= level <= 5 else None
