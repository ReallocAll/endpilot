"""Select and equip tools using the observed block and inventory."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from math import ceil, dist, floor, isfinite
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .block_data import MiningRule, VanillaBlockState, _vanilla_state_survival_break_observed
from .block_catalog import vanilla_blocks
from .blocks import BlockObservation, Blocks
from .containers import Containers, ContainerWindow, _same_slot
from .inventory import (
    HeldItemStack, Inventory, _DAMAGE_ARMOR_SLOTS, _InventoryMoveNotSubmitted, _MAIN_INVENTORY_SIZE,
    _PLAYER_CONTAINERS, _receipt_slot, _stack_snapshot,
)
from .item_user_data import read_item_user_data
from .player_state import PlayerEffect, _effect_from_packet
from .protocol import _supports_feature
from .range_transfer import (
    RangeTransferResult, _check_range, _DOUBLE_CHEST_SIZE, _known_slots, _receipt_stack,
    _SINGLE_CONTAINER_SIZE, _transfer_range,
)

if TYPE_CHECKING:
    from .bot import Bot


_WEB_DROP_TOOLS = {
    "minecraft:string": frozenset({
        "minecraft:wooden_sword", "minecraft:stone_sword", "minecraft:golden_sword", "minecraft:copper_sword",
        "minecraft:iron_sword", "minecraft:diamond_sword", "minecraft:netherite_sword",
    }),
    "minecraft:web": frozenset({"minecraft:shears"}),
}
_SILK_TOUCH_ORE_DROPS = {
    "minecraft:diamond_ore": "minecraft:diamond",
    "minecraft:deepslate_diamond_ore": "minecraft:diamond",
    "minecraft:iron_ore": "minecraft:raw_iron",
    "minecraft:deepslate_iron_ore": "minecraft:raw_iron",
}
_HASTE_I_SPEED_MULTIPLIER = 1.44
_CRACK_PROGRESS_SCALE = 65535


@dataclass(frozen=True, slots=True)
class _SilkTouchRule(MiningRule):
    silk_touch: bool


def _silk_touch(user_data: bytes, enchant_type) -> bool | None:
    # Even the no-NBT form has a marker and two list counts in a complete descriptor.
    if len(user_data) < 10:
        return None
    try:
        entries = read_item_user_data(user_data, _strict_enchantments=True).get("ench", [])
    except ValueError:
        return None
    levels = {}
    for entry in entries:
        enchantment, level = entry["id"], entry["lvl"]
        if enchantment in levels or level <= 0:
            return None
        levels[enchantment] = level
    silk_level = levels.get(int(enchant_type.SILK_TOUCH))
    if silk_level is None:
        return False
    # The pinned vanilla enchantment catalog makes Silk Touch and Fortune incompatible.
    return True if silk_level == 1 and int(enchant_type.FORTUNE) not in levels else None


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


@dataclass(frozen=True, slots=True)
class HarvestTool:
    """Tool in a player inventory slot, or bare hands when item_name is None.

    For bare hands, slot is None before equipping and a hotbar slot afterwards.
    speed_multiplier is the unmodified vanilla base speed relative to hands.
    """

    slot: int | None
    item_name: str | None
    speed_multiplier: float


@dataclass(frozen=True, slots=True)
class HarvestToolChest:
    """An observed ordinary chest and the slots authorized for a tool refill."""

    position: tuple[int, int, int]
    chest_slots: range
    inventory_slots: range = range(36)

    def __post_init__(self) -> None:
        if (not isinstance(self.position, tuple) or len(self.position) != 3
                or any(type(axis) is not int or not -(1 << 31) <= axis < (1 << 31) for axis in self.position)):
            raise ValueError("expected three integer block coordinates within signed 32-bit bounds")
        _check_range(self.chest_slots, _DOUBLE_CHEST_SIZE, "chest_slots")
        _check_range(self.inventory_slots, _MAIN_INVENTORY_SIZE, "inventory_slots")


@dataclass(frozen=True, slots=True)
class HarvestToolAcquisition:
    """Outcome, observed chest window, transfer progress and equipped tool."""

    status: str
    window: ContainerWindow | None = None
    transfer: RangeTransferResult | None = None
    tool: HarvestTool | None = None


@dataclass(frozen=True, slots=True)
class HarvestToolSupply:
    """Outcome, ordered chest attempts, and any tool selected during supply."""

    status: str
    attempts: tuple[HarvestToolAcquisition, ...] = ()
    tool: HarvestTool | None = None


class _HarvestEquipUnavailable(RuntimeError):
    pass


async def equip_harvest_tool_from_chest(
    bot: Bot, position: tuple[int, int, int], *, chest: tuple[int, int, int], chest_slots: range,
    inventory_slots: range = range(36), face: int = 1, timeout: float = 15, max_tools: int = 1,
) -> HarvestToolAcquisition:
    """Equip for an observed block, taking up to max_tools from a reachable chest if needed.

    Search the entire main inventory first. Chest slots use the active
    window's order, including the second half of a double chest. Inventory
    slots restrict the take's destination. Normal hotbar selection follows.

    Borrow an already open target window or close the one opened here.
    A different active window is busy. A pending block open is window_busy.
    Missing observations or an
    inconclusive take produce unobserved. A known shortage among the allowed
    chest slots produces tool_unavailable. A full destination or a rejected
    take keeps its range transfer stop reason. A confirmed take can be
    followed by equip_unavailable or window_changed.

    With max_tools greater than one, the call shares a single time budget.
    It equips the best confirmed tool when the limit is reached, the chest
    runs out of eligible tools, or the authorized destination is known full.

    Timeout, cancellation, connection and cleanup errors carry
    harvest_progress, including any confirmed transfer or selection.
    """
    _check_range(chest_slots, _DOUBLE_CHEST_SIZE, "chest_slots")
    _check_range(inventory_slots, _MAIN_INVENTORY_SIZE, "inventory_slots")
    _check_max_tools(max_tools)
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    harvest = bot._harvest_tools
    if harvest is None:
        raise RuntimeError("player has not joined")
    if max_tools > 1:
        supply = await harvest._equip_from_chests(
            bot, position, chests=(HarvestToolChest(chest, chest_slots, inventory_slots),),
            face=face, timeout=timeout, max_tools=max_tools, single=True,
        )
        if supply.attempts:
            attempt, = supply.attempts
            return replace(attempt, status=supply.status)
        return HarvestToolAcquisition(supply.status, tool=supply.tool)
    return await harvest._equip_from_chest(
        bot, position, chest=chest, chest_slots=chest_slots,
        inventory_slots=inventory_slots, face=face, timeout=timeout,
    )


async def equip_harvest_tool_from_chests(
    bot: Bot, position: tuple[int, int, int], *, chests: Sequence[HarvestToolChest],
    face: int = 1, timeout: float = 15, max_tools: int = 1,
) -> HarvestToolSupply:
    """Equip from the main inventory or the first usable chest in caller order.

    Supply currently reachable chests. An empty sequence tries the main
    inventory alone. Advance only after a confirmed shortage and the matching
    close of a chest opened here. Leave a borrowed window to its caller.
    Take up to max_tools from the first chest that can supply them. A
    confirmed take ends the chest search even when fewer tools are available.

    The time budget covers lock acquisition and normal operations. Settling
    already submitted window operations can take longer. An exception carries
    ordered evidence on harvest_supply_progress and keeps harvest_progress
    for the interrupted single acquisition when available.
    """
    if not isinstance(chests, Sequence) or isinstance(chests, (str, bytes, bytearray)):
        raise TypeError("chests must be a sequence of HarvestToolChest")
    snapshot = tuple(chests)
    if any(not isinstance(chest, HarvestToolChest) for chest in snapshot):
        raise TypeError("chests must contain only HarvestToolChest entries")
    _check_max_tools(max_tools)
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    harvest = bot._harvest_tools
    if harvest is None:
        raise RuntimeError("player has not joined")
    return await harvest._equip_from_chests(bot, position, chests=snapshot, face=face, timeout=timeout, max_tools=max_tools)


def _check_max_tools(max_tools):
    if type(max_tools) is not int or max_tools <= 0:
        raise ValueError("max_tools must be a positive integer")


class HarvestTools:
    def __init__(
        self, blocks: Blocks, inventory: Inventory, containers: Containers, item_names: dict[int, str],
        *, ordinary_mining: Callable[[], Literal["no_observed_effect", "haste_i"] | None] | None = None,
        ordinary_mining_effects: Callable[[], tuple[PlayerEffect, ...] | None] | None = None,
    ):
        self._blocks = blocks
        self._inventory = inventory
        self._containers = containers
        self._item_names = item_names
        self._ordinary_mining = ordinary_mining
        self._ordinary_mining_effects = ordinary_mining_effects
        self._equip_lock = asyncio.Lock()
        self._pending_mining_motion_tick: int | None = None
        self._mining_effect_deadlines: dict[int, tuple[PlayerEffect, float]] = {}
        self._unsubscribe = None

    def start(self) -> None:
        if _supports_feature(self._blocks.packets.protocol.number, "ordinary_survival_actions"):
            self._unsubscribe = self._blocks.packets.subscribe_raw(self._observe_mining_packet)

    def close(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()

    def _observe_mining_packet(self, raw, *, startup: bool = False) -> None:
        protocol = self._blocks.packets.protocol
        if not _supports_feature(protocol.number, "ordinary_survival_actions"):
            return
        b = protocol.binding
        movement = self._blocks.movement
        if raw.packet_id == b.SetActorMotionPacket.ID:
            report = protocol.decode(raw)
            if int(report.runtime_id) == movement.player_id and any((report.motion.x, report.motion.y, report.motion.z)):
                # Use the next local input number. The actor motion's server tick is a different clock.
                self._pending_mining_motion_tick = movement._tick
        elif raw.packet_id == b.CorrectPlayerMovePredictionPacket.ID and self._pending_mining_motion_tick is not None:
            # Movement receives this packet first and only changes this witness for accepted player corrections.
            grounding = movement._server_grounding
            if (grounding is not None and grounding[0] >= self._pending_mining_motion_tick and grounding[1]
                    and grounding[2] is movement.position and not any(grounding[3])
                    and movement.observed_feet_position is not None):
                self._pending_mining_motion_tick = None
        elif not startup and raw.packet_id == b.MobEffectPacket.ID:
            report = protocol.decode(raw)
            if report.runtime_id != movement.player_id or report.effect_id not in (3, 4):
                return
            events = b.MobEffectPacket.Event
            if report.event_id in (events.ADD, events.UPDATE) and report.effect_duration_ticks > 0:
                # The snapshot keeps the advertised duration. Only a live receipt can bound its freshness.
                effect = _effect_from_packet(report)
                self._mining_effect_deadlines[effect.id] = (effect, monotonic() + effect.duration_ticks / 20)
            else:
                self._mining_effect_deadlines.pop(int(report.effect_id), None)
        elif raw.packet_id == b.ChangeDimensionPacket.ID:
            self._mining_effect_deadlines.clear()
        elif raw.packet_id == b.RespawnPacket.ID:
            report = protocol.decode(raw)
            if report.runtime_id in (0, movement.player_id) and report.state in (
                b.PlayerRespawnState.SEARCHING_FOR_SPAWN, b.PlayerRespawnState.READY_TO_SPAWN,
            ):
                self._mining_effect_deadlines.clear()

    def _mining_effect_multiplier(self) -> float | None:
        effects = None if self._ordinary_mining_effects is None else self._ordinary_mining_effects()
        if not effects:
            return None
        now = monotonic()
        multiplier = 1.0
        for effect in effects:
            level = effect.amplifier + 1
            if not 1 <= level <= 3:
                return None
            observed = self._mining_effect_deadlines.get(effect.id)
            if observed is None or observed[0] != effect or now >= observed[1]:
                return None
            if effect.id == 3:
                # (1 + 0.2 times level) times 1.2 to the power of level.
                multiplier *= (5 + level) * 6**level / 5**(level + 1)
            elif effect.id == 4:
                multiplier *= 21**level / 100**level
            else:
                return None
        return multiplier

    def best(
        self, position: tuple[int, int, int], *, require_harvest: bool = True, requested_drop_id: int | None = None,
        prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        return self._best(
            position, self._inventory.slots, require_harvest=require_harvest,
            requested_drop_id=requested_drop_id, strict_drop=True, prefer_held_on_tie=prefer_held_on_tie,
        )

    def estimate_mining_ticks(self, position: tuple[int, int, int]) -> int | None:
        blocks, inventory = self._blocks, self._inventory
        if (self._pending_mining_motion_tick is not None or blocks._custom_blocks or blocks._closed
                or blocks.packets._reader_end_result()[0]
                or self._ordinary_mining is None):
            return None
        effect = self._ordinary_mining()
        multiplier = self._mining_effect_multiplier() if effect is None else None
        if effect is None and multiplier is None:
            return None
        target = blocks.observed_block(position)
        state = None if target is None else blocks._vanilla_state(target.runtime_id)
        if state is None or state.mining_rule is None or not _vanilla_state_survival_break_observed(
            target.runtime_id, hashed=blocks.hashed_runtime_ids, protocol=blocks._protocol,
        ):
            return None
        known = vanilla_blocks(blocks._protocol).get(state.name)
        if known is None or not isfinite(known.hardness) or known.hardness < 0:
            return None

        slot = inventory.selected_slot
        held = inventory._known_main_transfer_slot(slot)
        if not (inventory._has_confirmed_selection(slot, held)
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(held))):
            return None
        if held.id:
            name = self._item_names.get(int(held.id))
            properties = None if name is None else known.tool_properties(name)
            if properties is None or properties.qualifies_for_drops is None:
                return None
            data = bytes(held.user_data_buffer)
            enchant_type = inventory.packets.protocol.binding.Enchant.Type
            bonus = _ordinary_efficiency_bonus(
                data, int(enchant_type.EFFICIENCY), unbreaking_id=int(enchant_type.UNBREAKING),
            )
            if bonus is None:
                return None
            unenchanted_tool = bonus == 0
            speed = properties.speed_multiplier
            if _efficiency_applies(name, speed):
                speed += bonus
            qualifies = properties.qualifies_for_drops
        else:
            # Unknown qualification applies to the whole generated profile, including bare hands.
            measured = next(iter(known._tools.values()), None)
            if measured is None or measured.qualifies_for_drops is None:
                return None
            speed, qualifies = 1, state.mining_rule.required is None
            unenchanted_tool = False

        if (blocks.movement is None or not blocks.movement._can_send_input
                or (multiplier is not None and (not qualifies or not unenchanted_tool))):
            return None
        submerged = not self._ordinary_mining_stance()
        if submerged:
            if not qualifies or not unenchanted_tool or not self._ordinary_mining_stance(submerged=True):
                return None
            divisor = self._submerged_mining_speed_divisor()
            if divisor is None:
                return None
            if effect == "haste_i":
                multiplier = self._mining_effect_multiplier()
                if multiplier is None:
                    return None
            speed /= divisor
        elif effect == "haste_i":
            multiplier = _HASTE_I_SPEED_MULTIPLIER
        if multiplier is not None:
            speed *= multiplier
        ticks = known.hardness * (30 if qualifies else 100) / speed
        if submerged and multiplier is not None and ticks > _CRACK_PROGRESS_SCALE:
            # This regime reports zero encoded progress, so completion has not been established.
            return None
        return max(1, ceil(ticks))

    def _submerged_mining_speed_divisor(self) -> int | None:
        inventory = self._inventory
        endpoint = _DAMAGE_ARMOR_SLOTS[0]
        if inventory._swap_slots_need_observation((endpoint,)) or inventory._requests_for_endpoints((endpoint,)):
            return None
        # A current server description establishes an empty slot or the helmet's NBT.
        head = _stack_snapshot(inventory._damage_descriptors.get(endpoint))
        if head is None or head != _stack_snapshot(inventory.armor_slots.get(0)):
            return None
        if head.item_id == 0:
            return 5 if head.count == 0 and not head.net_id else None
        if (head.count != 1 or self._item_names.get(head.item_id) != "minecraft:iron_helmet"
                or len(head.user_data_buffer) < 10):
            return None
        try:
            nbt = read_item_user_data(head.user_data_buffer, _strict_enchantments=True)
        except ValueError:
            return None
        if nbt.keys() - {"Damage", "ench"}:
            return None
        enchants = nbt.get("ench", [])
        if not enchants:
            return 5
        aqua_affinity_id = int(inventory.packets.protocol.binding.Enchant.Type.AQUA_AFFINITY)
        return 1 if enchants == [{"id": aqua_affinity_id, "lvl": 1}] else None

    def _best(
        self, position: tuple[int, int, int], slots: dict[int, object], *, requested_drop_id: int | None = None,
        require_harvest: bool = True, strict_drop: bool = False, prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        target = self._blocks.observed_block(position)
        rule = self._mining_rule(target, requested_drop_id=requested_drop_id, strict_drop=strict_drop)
        if rule is None:
            return None
        tool, _ = self._rank_tools(target, rule, slots, require_harvest=require_harvest,
                                   keep_current=requested_drop_id is None, prefer_held_on_tie=prefer_held_on_tie)
        return tool

    def _rank_tools(self, target, rule, slots, *, require_harvest, keep_current, prefer_held_on_tie):
        best, full_fallback = self._rank_inventory(rule, slots, require_harvest=require_harvest,
                                                   prefer_held_on_tie=prefer_held_on_tie)
        if keep_current and not full_fallback and best is not None and best.item_name is not None:
            held = self._first_tick_held_tool(target, rule, slots, best, prefer_held_on_tie=prefer_held_on_tie)
            if held is not None:
                return held, False
        return best, full_fallback

    def _first_tick_held_tool(self, target, rule, slots, best, *, prefer_held_on_tie) -> HarvestTool | None:
        blocks, inventory = self._blocks, self._inventory
        slot = inventory.selected_slot
        if (blocks._protocol != 2225 or slot == best.slot or blocks._custom_blocks
                or self._ordinary_mining is None):
            return None
        current = slots.get(slot)
        if not (inventory._has_confirmed_selection(slot, current)
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(current))):
            return None
        name = self._item_names.get(int(current.id), "")
        state = blocks._vanilla_state(target.runtime_id)
        if state is None:
            return None
        effect = self._ordinary_mining()
        if name == best.item_name == "minecraft:shears":
            if effect != "no_observed_effect" or state.name != "minecraft:oak_leaves":
                return None
        elif (prefer_held_on_tie and effect == "no_observed_effect"
                and name == best.item_name == "minecraft:iron_shovel" and state.name == "minecraft:dirt"):
            if self.estimate_mining_ticks(target.position) != 1:
                return None
        else:
            family = name.rpartition("_")[2]
            if family not in ("pickaxe", "shovel") or not best.item_name.endswith("_" + family):
                return None
            if effect != "haste_i" and not (
                effect == "no_observed_effect" and family == "pickaxe" and state.name == "minecraft:netherrack"
            ):
                return None
        known = vanilla_blocks(blocks._protocol).get(state.name)
        if known is None or not isfinite(known.hardness) or known.hardness <= 0:
            return None
        enchant_type = inventory.packets.protocol.binding.Enchant.Type
        efficiency_id = int(enchant_type.EFFICIENCY)
        # Stock netherrack tests measured the same progress with and without Unbreaking.
        unbreaking_id = (int(enchant_type.UNBREAKING)
                         if effect == "haste_i" and state.name == "minecraft:netherrack" and name.endswith("_pickaxe")
                         else None)
        # Both eligible tools must cross the first-tick threshold in ordinary
        # dry survival. The Haste I factor is from the 2225 stock comparison.
        multiplier = _HASTE_I_SPEED_MULTIPLIER if effect == "haste_i" else 1.0
        for item, item_name in ((current, name), (slots[best.slot], best.item_name)):
            props = known.tool_properties(item_name)
            if (props is None or props.qualifies_for_drops is not True
                    or (rule.required is not None and item_name not in rule.required)
                    or props.speed_multiplier <= 1 or props.speed_multiplier != rule.speeds.get(item_name)):
                return None
            bonus = _ordinary_efficiency_bonus(bytes(item.user_data_buffer), efficiency_id, unbreaking_id=unbreaking_id)
            if bonus is None:
                return None
            speed = props.speed_multiplier + bonus
            if speed * multiplier < known.hardness * 30:
                return None
        if not self._ordinary_mining_stance():
            return None
        return HarvestTool(slot, name, rule.speeds[name])

    def _ordinary_mining_stance(self, *, submerged: bool = False) -> bool:
        blocks = self._blocks
        movement = blocks.movement
        # A pose request can be pending while the last actor data still reports standing.
        if (movement is None or movement._pose_candidate is not None or movement._pose_intents
                or movement._entity_cursor_pose() is None or movement._stationary_mining_pose() is None):
            return False
        motion = movement.state
        observed_feet = movement.observed_feet_position
        if (motion.moving or motion.sneaking or motion.feet_position is None
                or dist(observed_feet, motion.feet_position) > .01):
            return False
        x, y, z = observed_feet
        feet = floor(x), round(y), floor(z)
        # Keep the observed ordinary player body within its known clear column.
        if abs(y - feet[1]) > .01 or any(abs(value - cell - .5) >= .19 for value, cell in ((x, feet[0]), (z, feet[2]))):
            return False
        support = (feet[0], feet[1] - 1, feet[2])
        if submerged:
            # The surrounding source blocks and the layer above the head establish the still pool.
            x, y, z = feet
            supported = blocks.hashed_runtime_ids and blocks._stance_support(support) is True and all(
                blocks._still_water((x + dx, y + dy, z + dz)) is True
                for dx in (-1, 0, 1) for dy in (0, 1, 2) for dz in (-1, 0, 1)
            )
        else:
            supported = blocks._flat_stance(feet) is True
        return supported and blocks._stance_air(blocks.observed_block(support, layer=1)) is True

    def _mining_rule(
        self, block: BlockObservation | None, *, requested_drop_id: int | None = None,
        strict_drop: bool = False,
    ) -> MiningRule | None:
        state = None if block is None else self._blocks._vanilla_state(block.runtime_id)
        if state is None:
            return None
        requested_rule = self._requested_drop_rule(state, requested_drop_id)
        if strict_drop and requested_drop_id is not None:
            return requested_rule
        return requested_rule or state.mining_rule

    def _requested_drop_rule(
        self, state: VanillaBlockState | None, requested_drop_id: int | None,
    ) -> MiningRule | None:
        if requested_drop_id is None or state is None or state.mining_rule is None:
            return None
        rule = state.mining_rule
        requested = self._item_names.get(requested_drop_id)
        if state.name == "minecraft:web" and (required := _WEB_DROP_TOOLS.get(requested)) is not None:
            return replace(rule, required=required if rule.required is None else rule.required & required)
        ordinary_drop = _SILK_TOUCH_ORE_DROPS.get(state.name)
        if ordinary_drop is not None and requested in (ordinary_drop, state.name):
            return _SilkTouchRule(rule.required, rule.speeds, silk_touch=requested == state.name)
        return None

    def _matches_drop_enchantment(self, rule: MiningRule, user_data: bytes) -> bool:
        if not isinstance(rule, _SilkTouchRule):
            return True
        enchant_type = self._inventory.packets.protocol.binding.Enchant.Type
        return _silk_touch(bytes(user_data), enchant_type) is rule.silk_touch

    def _has_equipped_drop_tool(self, block: BlockObservation, tool: HarvestTool, requested_drop_id: int) -> bool:
        rule = self._requested_drop_rule(self._blocks._vanilla_state(block.runtime_id), requested_drop_id)
        if rule is None:
            return True
        slot = self._inventory.selected_slot
        if slot != tool.slot:
            return False
        held = self._inventory.item_or_empty(slot)
        held_name = self._item_names.get(int(held.id))
        if (held.id == 0 or held.stack_size <= 0 or held_name != tool.item_name or held_name not in rule.required
                or not self._matches_drop_enchantment(rule, held.user_data_buffer)):
            return False
        equipment = self._inventory._selected_equipment
        # BDS can correct the held item without updating that slot's inventory stack.
        if equipment is None:
            return True
        return (equipment.item_id == int(held.id) and equipment.count > 0
                and self._matches_drop_enchantment(rule, equipment.user_data_buffer))

    def _available_inventory_slots(self, slots: dict[int, object], *, for_write=False) -> dict[int, object]:
        inventory = self._inventory
        return {slot: item for slot, item in slots.items()
                if 0 <= slot < _MAIN_INVENTORY_SIZE
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(item)) and (
                    inventory._can_plan_main_slot_write(slot) if for_write
                    else not inventory._main_transfer_slot_is_unconfirmed(slot)
                )}

    def _current_occupied_inventory(self, slots):
        inventory = self._inventory
        indices = range(_MAIN_INVENTORY_SIZE)
        if len(slots) < _MAIN_INVENTORY_SIZE or not inventory._main_inventory_is_known_full():
            return False
        return all((item := slots.get(slot)) is not None and item.id in self._item_names
                   and _stack_snapshot(item) == inventory._observed_stack(slot) for slot in indices)

    def _best_in_inventory(
        self, rule: MiningRule, slots: dict[int, object], *, require_harvest: bool = True,
    ) -> HarvestTool | None:
        best, _ = self._rank_inventory(rule, slots, require_harvest=require_harvest)
        return best

    def _rank_inventory(self, rule, slots, *, require_harvest, prefer_held_on_tie=False):
        inventory = self._inventory
        slots = self._available_inventory_slots(slots)
        selected = inventory.selected_slot
        prefer_selected_on_tie = (prefer_held_on_tie
                                  and inventory._has_confirmed_selection(selected, slots.get(selected)))
        best = self._best_in_slots(rule, slots, selected=selected, require_harvest=require_harvest,
                                   prefer_selected_on_tie=prefer_selected_on_tie)
        if best is None or best.slot is not None or not self._current_occupied_inventory(slots):
            return best, False

        # In the current rules, a bare-hand winner ties the selected carried item.
        carried = self._best_in_slots(rule, slots, selected=selected, require_harvest=require_harvest,
                                      allow_bare_hands=False)
        return (carried, True) if carried is not None else (best, False)

    def _best_in_slots(
        self, rule: MiningRule, slots: dict[int, object], *, selected: int | None = None,
        require_harvest: bool = True, allow_bare_hands: bool = True, prefer_selected_on_tie: bool = False,
    ) -> HarvestTool | None:
        required = rule.required
        best = HarvestTool(None, None, 1.0) if allow_bare_hands and (required is None or not require_harvest) else None
        best_score = 1.0 if require_harvest else (10 if required is None else 3)
        efficiency_id = int(self._inventory.packets.protocol.binding.Enchant.Type.EFFICIENCY)
        # Visit the selected slot first. An explicit preference can also win its tie against bare hands.
        for slot in sorted(slots, key=lambda index: (index != selected, index)):
            item = slots[slot]
            if int(item.id) == 0 or int(item.stack_size) <= 0:
                continue
            name = self._item_names.get(int(item.id))
            if name is None:
                continue
            harvestable = required is None or name in required
            if require_harvest and not harvestable:
                continue
            if isinstance(rule, _SilkTouchRule) and not self._matches_drop_enchantment(rule, item.user_data_buffer):
                continue
            base_speed = rule.speeds.get(name, 1.0)
            speed = base_speed
            if _efficiency_applies(name, base_speed) and item.user_data_buffer:
                speed += _efficiency_bonus(bytes(item.user_data_buffer), efficiency_id)
            # For the same block, harvestable and non-harvestable breaks use divisors 30 and 100.
            score = speed if require_harvest else speed * (10 if harvestable else 3)
            keep_held = (prefer_selected_on_tie and slot == selected and score == best_score
                         and harvestable == (required is None))
            if best is None or score > best_score or keep_held:
                best = HarvestTool(slot, name, base_speed)
                best_score = score
        return best

    def _known_item_slots(self, slots, indices: range | tuple[int, ...]) -> bool:
        known = _known_slots(slots, indices)
        return (len(known) == len(indices) and all(
            stack.id == 0 or int(stack.id) in self._item_names for stack in known.values()
        ))

    def _choose_chest_tool(self, rule: MiningRule, slots, indices: range) -> HarvestTool | None:
        eligible = tuple(slot for slot in indices if self._containers._can_plan_container_slot_write(slot))
        if not self._known_item_slots(slots, eligible):
            raise _InventoryMoveNotSubmitted("unobserved")
        choice = self._best_in_slots(rule, {slot: slots[slot] for slot in eligible})
        if choice is None and len(eligible) != len(indices):
            raise _InventoryMoveNotSubmitted("unobserved")
        return choice

    def _inventory_is_observed(self, slots, *, submitting: int | None) -> bool:
        inventory = self._inventory
        indices = range(_MAIN_INVENTORY_SIZE)
        if (not self._known_item_slots(slots, indices)
                or self._inventory_has_pending(indices, submitting=submitting)):
            return False
        predicted = inventory.client_slots()
        return all(_same_slot(slots[slot], predicted.get(slot)) for slot in indices)

    def _inventory_has_pending(self, indices: range | tuple[int, ...], *, submitting: int | None = None) -> bool:
        inventory = self._inventory
        if any(inventory._main_transfer_slot_is_unconfirmed(index) for index in indices):
            return True
        own_request = inventory._pending_requests.get(submitting)
        return any(request is not own_request for request in inventory._requests_for_endpoints(
            {(None, slot) for slot in indices}
        ))

    def _observed_chest(self, position: tuple[int, int, int]) -> BlockObservation | None:
        block = self._blocks.observed_block(position)
        state = None if block is None else self._blocks._vanilla_state(block.runtime_id)
        return block if state is not None and state.name == "minecraft:chest" else None

    def _refill_chest(
        self, target: BlockObservation, position: tuple[int, int, int], *, requested_drop_id: int | None = None,
    ) -> BlockObservation | None:
        rule = self._mining_rule(target, requested_drop_id=requested_drop_id)
        slots = self._inventory.slots
        if (rule is not None and rule.required is not None and self._best_in_inventory(rule, slots) is None
                and self._inventory_is_observed(slots, submitting=None)):
            return self._observed_chest(position)
        return None

    def _window_busy(self) -> str | None:
        containers = self._containers
        if containers.window is not None or containers._inventory_open is not None or containers._entity_opening:
            return "busy"
        return "window_busy" if containers._block_open_requests else None

    def _check_session(self, bot: Bot) -> None:
        if bot._harvest_tools is not self or self._inventory._request_stream_ended:
            raise ConnectionError("harvest tool session ended")

    async def _equip_from_chests(self, bot, position, *, chests, face, timeout, max_tools, single=False):
        blocks = self._blocks
        target = blocks.observed_block(position)
        epoch = blocks._mining_epoch
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        attempts = []
        tool = None
        owned_window = None

        def remember_window(window):
            nonlocal owned_window
            owned_window = window

        def result(status):
            return HarvestToolSupply(status, tuple(attempts), tool)

        async def acquire():
            nonlocal owned_window, tool
            async with self._equip_lock:
                self._check_session(bot)
                if target is None:
                    return result("unobserved")
                for chest in (None, *chests):
                    owned_window = None
                    try:
                        acquisition = await self._equip_from_chest(
                            bot, position, chest=None if chest is None else chest.position,
                            chest_slots=range(0) if chest is None else chest.chest_slots,
                            inventory_slots=range(36) if chest is None else chest.inventory_slots,
                            face=face, timeout=max(0, deadline - loop.time()), expected_target=target,
                            expected_epoch=epoch, on_owned_window=remember_window, supply_deadline=deadline,
                            max_tools=max_tools,
                        )
                    except (Exception, asyncio.CancelledError) as error:
                        progress = getattr(error, "harvest_progress", None)
                        if progress is not None:
                            tool = progress.tool
                            if chest is not None:
                                attempts.append(progress)
                        raise
                    tool = acquisition.tool
                    if chest is not None and (acquisition.window is not None or acquisition.status != "equipped"):
                        attempts.append(acquisition)
                    self._check_session(bot)
                    if blocks._mining_epoch != epoch or blocks.observed_block(position) != target:
                        return result("unobserved")
                    if acquisition.status != "tool_unavailable" or acquisition.transfer is not None:
                        return result(acquisition.status)
                    if chest is not None:
                        if owned_window is None or acquisition.window is not owned_window:
                            return result(acquisition.status)
                        if (busy := self._window_busy()) is not None:
                            return result(busy)
                return result("tool_unavailable")

        operation = asyncio.create_task(acquire())
        try:
            async with asyncio.timeout_at(deadline):
                return await asyncio.shield(operation)
        except (Exception, asyncio.CancelledError) as error:
            if not operation.done():
                # Forward the interruption once. Keep the lock with the attempt
                # while it settles its submitted open or close, even on a second cancel.
                operation.cancel()
                while not operation.done():
                    try:
                        await asyncio.wait((operation,))
                    except asyncio.CancelledError:
                        continue
            try:
                operation.result()
            except (Exception, asyncio.CancelledError) as failure:
                if failure is not error:
                    for name in ("harvest_progress", "transfer_progress"):
                        if hasattr(failure, name):
                            setattr(error, name, getattr(failure, name))
                    for note in getattr(failure, "__notes__", ()):
                        error.add_note(note)
            if single:
                if not hasattr(error, "harvest_progress"):
                    error.harvest_progress = attempts[-1] if attempts else HarvestToolAcquisition("unobserved", tool=tool)
            else:
                error.harvest_supply_progress = result("interrupted")
            raise

    async def _close_supply_window(self, *, timeout, _expected_window):
        close = asyncio.create_task(self._containers.close_window(timeout=timeout, _expected_window=_expected_window))
        try:
            return await asyncio.shield(close)
        except asyncio.CancelledError as error:
            try:
                await asyncio.shield(close)
            except (Exception, asyncio.CancelledError) as cleanup_error:
                error.add_note(f"harvest supply close failed: {cleanup_error!r}")
            raise

    async def _equip_from_chest(
        self, bot: Bot, position: tuple[int, int, int], *, chest: tuple[int, int, int] | None, chest_slots: range,
        inventory_slots: range, face: int, timeout: float, expected_target: BlockObservation | None = None,
        expected_chest: BlockObservation | None = None, expected_epoch: int | None = None,
        click_pos: tuple[float, float, float] | None = None,
        on_owned_window: Callable[[ContainerWindow], None] | None = None,
        requested_drop_id: int | None = None, supply_deadline: float | None = None, max_tools: int = 1,
    ) -> HarvestToolAcquisition:
        blocks, inventory, containers = self._blocks, self._inventory, self._containers
        target = blocks.observed_block(position) if expected_target is None else expected_target
        epoch = blocks._mining_epoch if expected_epoch is None else expected_epoch
        rule = self._mining_rule(target, requested_drop_id=requested_drop_id)
        window: ContainerWindow | None = None
        owned_window: ContainerWindow | None = None
        transfer: RangeTransferResult | None = None
        tool: HarvestTool | None = None
        status = "unobserved"
        failure = None
        close_window = containers.close_window if supply_deadline is None else self._close_supply_window

        def current_inventory():
            self._check_session(bot)
            if rule is None or blocks._mining_epoch != epoch or blocks.observed_block(position) != target:
                return None
            return inventory.slots

        def check_supply_deadline():
            if supply_deadline is not None and asyncio.get_running_loop().time() >= supply_deadline:
                raise TimeoutError("harvest tool supply timed out before submission")

        def require_shortage(*, submitting=None, received=None, equipping=False):
            check_supply_deadline()
            slots = current_inventory()
            if slots is None:
                raise _InventoryMoveNotSubmitted("unobserved")
            others = slots
            if received:
                for slot, stack in received.items():
                    if (_stack_snapshot(slots.get(slot)) != stack
                            or _stack_snapshot(inventory.item_or_empty(slot)) != stack):
                        raise _InventoryMoveNotSubmitted("equip_unavailable")
                others = {slot: item for slot, item in slots.items() if slot not in received}
            if self._best_in_inventory(rule, others) is not None:
                raise _InventoryMoveNotSubmitted("inventory_available")
            if not equipping and not self._inventory_is_observed(slots, submitting=submitting):
                raise _InventoryMoveNotSubmitted("unobserved")
            return slots

        def is_target_window(current):
            return (current is not None and current.position == chest and current.container_type == "CONTAINER"
                    and current.entity_unique_id == -1)

        def remember_window(current):
            nonlocal owned_window, window
            window = owned_window = current
            if on_owned_window is not None:
                on_owned_window(current)

        async def equip_inventory(choice, slots, *, confirmed=False, received=None, extra_check=None):
            nonlocal tool

            def require_equip_window():
                self._check_session(bot)
                if window is not None and containers.window is not window:
                    raise _InventoryMoveNotSubmitted("window_changed")

            def before_slot_use(*indices):
                require_equip_window()
                if self._inventory_has_pending(indices):
                    raise _InventoryMoveNotSubmitted("equip_unavailable" if confirmed else "unobserved")

            def before_write():
                check_supply_deadline()
                require_equip_window()
                if current_inventory() is None:
                    raise _InventoryMoveNotSubmitted("unobserved")
                if extra_check is not None:
                    extra_check()

            try:
                if choice.slot is not None:
                    before_slot_use(choice.slot)
                tool = await self._equip_tool(choice, slots, timeout=timeout, confirmed=confirmed,
                                              before_slot_use=before_slot_use,
                                              before_write=before_write if supply_deadline is not None else None,
                                              close_window=close_window, received=received)
            except _InventoryMoveNotSubmitted as stopped:
                return str(stopped)
            except _HarvestEquipUnavailable:
                pass
            self._check_session(bot)
            if window is not None and containers.window is not window:
                return "window_changed"
            return "equip_unavailable" if tool is None else "equipped"

        async def take_one(choice, contents, require_source, *, received=None, time_left):
            chosen = _stack_snapshot(contents[choice.slot])
            moved = None

            def before_take(request_id):
                require_shortage(submitting=request_id, received=received)
                require_source()
                if _stack_snapshot((containers.slots or {}).get(choice.slot)) != chosen:
                    raise _InventoryMoveNotSubmitted("unobserved")

            def confirm(slot, stack):
                nonlocal moved
                moved = slot, stack

            reply = await _transfer_range(
                bot, direction="take", item=choice.item_name, count=1,
                source_slots=range(choice.slot, choice.slot + 1), destination_slots=inventory_slots,
                match=lambda stack: stack == chosen, timeout=time_left, before_write=before_take, on_confirmed=confirm,
            )
            return reply, moved

        async def take_and_equip():
            nonlocal window, transfer
            active = containers.window
            if active is not None and (expected_chest is not None or not is_target_window(active)):
                return "busy"
            chest_block = self._observed_chest(chest)
            if chest_block is None or (expected_chest is not None and chest_block != expected_chest):
                return "unobserved"

            def require_same_chest():
                if blocks.observed_block(chest) != chest_block:
                    raise _InventoryMoveNotSubmitted("unobserved")

            def before_click():
                nonlocal window
                require_shortage()
                require_same_chest()
                if containers.window is not None:
                    if expected_chest is None and is_target_window(containers.window):
                        window = containers.window
                        raise _InventoryMoveNotSubmitted("borrowed_window")
                    raise _InventoryMoveNotSubmitted("busy")
                if containers._inventory_open is not None or containers._entity_opening:
                    raise _InventoryMoveNotSubmitted("busy")
                if click_pos is not None:
                    point = tuple(cell + offset for cell, offset in zip(chest, click_pos, strict=True))
                    if not blocks._use_position_in_range(blocks.movement.raycast_pose[0], chest):
                        raise _InventoryMoveNotSubmitted("unobserved")
                    hit = blocks.raycast_block_towards(point, blocks.ordinary_chest_selection_range)
                    if (hit.position != chest or hit.face != face or hit.click_pos is None
                            or dist(hit.click_pos, click_pos) > 1e-6):
                        raise _InventoryMoveNotSubmitted("unobserved")

            if active is None:
                try:
                    await containers.open(chest, blocks, face=face, timeout=timeout,
                                          _click_pos=click_pos, _before_click=before_click,
                                          _on_observed=remember_window)
                except _InventoryMoveNotSubmitted as stopped:
                    if str(stopped) != "borrowed_window":
                        raise
            else:
                window = active

            chest_items = await containers.wait_for_slots(timeout=timeout, _expected_window=window)
            require_shortage()
            require_same_chest()
            width = containers._observed_window_slot_count(window)
            layout = containers._layout_token
            if (width not in (_SINGLE_CONTAINER_SIZE, _DOUBLE_CHEST_SIZE)
                    or containers._observed_window_block_name(window) != "minecraft:chest"):
                return "unobserved"
            _check_range(chest_slots, width, "chest_slots")
            if max_tools > 1:
                return await take_multiple(layout, require_same_chest)
            choice = self._choose_chest_tool(rule, chest_items, chest_slots)
            if choice is None:
                return "tool_unavailable"
            transfer, received = await take_one(choice, chest_items, require_same_chest, time_left=timeout)
            if transfer.stop_reason == "inventory_available":
                transfer = None
                raise _InventoryMoveNotSubmitted("inventory_available")
            self._check_session(bot)
            if containers.window is not window or containers._layout_token is not layout:
                return "window_changed"
            if received is None:
                return ("unobserved" if transfer.stop_reason in ("unconfirmed", "source_exhausted")
                        else transfer.stop_reason)
            slot, stack = received
            slots = current_inventory()
            if slots is None:
                return "unobserved"
            if _stack_snapshot(slots.get(slot)) != stack:
                return "equip_unavailable"
            return await equip_inventory(replace(choice, slot=slot), slots, confirmed=True)

        async def take_multiple(layout, require_same_chest):
            nonlocal transfer
            steps = []
            received = {}
            loop = asyncio.get_running_loop()

            def require_source():
                if containers.window is not window or containers._layout_token is not layout:
                    raise _InventoryMoveNotSubmitted("window_changed")
                require_same_chest()

            def require_equipment():
                require_source()
                return require_shortage(received=received, equipping=True)

            def record(reason):
                nonlocal transfer
                transfer = RangeTransferResult(max_tools, tuple(steps), reason)

            try:
                for _ in range(max_tools):
                    require_source()
                    require_shortage(received=received)
                    contents = containers.slots or {}
                    choice = self._choose_chest_tool(rule, contents, chest_slots)
                    if choice is None:
                        if not steps:
                            return "tool_unavailable"
                        record("source_exhausted")
                        break

                    reply, moved = await take_one(
                        choice, contents, require_source, received=received, time_left=max(0, supply_deadline - loop.time()),
                    )
                    steps.extend(reply.steps)
                    record(reply.stop_reason)
                    require_source()
                    if moved is None:
                        if received and reply.stop_reason == "destination_full":
                            break
                        return ("unobserved" if reply.stop_reason in ("unconfirmed", "source_exhausted")
                                else reply.stop_reason)
                    slot, stack = moved
                    received[slot] = stack
                    # Keep partial progress even if the next write has not started.
                    record("unconfirmed")
                else:
                    record("complete")

                slots = require_equipment()
                choice = self._best_in_slots(rule, {slot: slots[slot] for slot in received})
                status = await equip_inventory(choice, slots, confirmed=True, received=received, extra_check=require_equipment)
                if status in ("inventory_available", "equip_unavailable", "window_changed", "unobserved"):
                    record(status)
                return status
            except _InventoryMoveNotSubmitted as stopped:
                if steps:
                    record(str(stopped))
                return str(stopped)
            except (Exception, asyncio.CancelledError) as error:
                pending = getattr(error, "transfer_progress", None)
                if pending is not None:
                    steps.extend(pending.steps)
                    record(pending.stop_reason)
                elif steps and transfer.stop_reason == "unconfirmed" and isinstance(error, asyncio.CancelledError):
                    record("cancelled")
                if transfer is not None:
                    error.transfer_progress = transfer
                raise

        async def acquire():
            slots = current_inventory()
            if slots is None:
                return "unobserved"
            if expected_chest is not None:
                if (busy := self._window_busy()) is not None:
                    return busy
                if self._observed_chest(chest) != expected_chest:
                    return "unobserved"
            choice = self._best_in_inventory(rule, self._available_inventory_slots(slots, for_write=True))
            if choice is not None:
                return await equip_inventory(choice, slots)
            if not self._inventory_is_observed(slots, submitting=None):
                return "unobserved"
            if chest is None:
                return "tool_unavailable"
            try:
                return await take_and_equip()
            except _InventoryMoveNotSubmitted as stopped:
                if str(stopped) != "inventory_available" or max_tools > 1:
                    return str(stopped)
                if window is not None and containers.window is not window:
                    return "window_changed"
                slots = current_inventory()
                choice = None if slots is None else self._best_in_inventory(
                    rule, self._available_inventory_slots(slots, for_write=True),
                )
                return "unobserved" if choice is None else await equip_inventory(choice, slots)

        try:
            async with (self._equip_lock if supply_deadline is None else nullcontext()):
                try:
                    status = await acquire()
                except (Exception, asyncio.CancelledError) as error:
                    failure = error
                    transfer = getattr(error, "transfer_progress", transfer)
                    raise
                finally:
                    if owned_window is not None:
                        try:
                            closed = await close_window(timeout=timeout, _expected_window=owned_window)
                            if closed is None and failure is None:
                                status = "window_changed"
                            elif status == "equipped" and expected_chest is not None:
                                status = self._window_busy() or status
                        except (Exception, asyncio.CancelledError) as error:
                            if failure is None:
                                raise
                            failure.add_note(f"harvest chest close failed: {error!r}")
        except (Exception, asyncio.CancelledError) as error:
            error.harvest_progress = HarvestToolAcquisition(status, window, transfer, tool)
            raise
        return HarvestToolAcquisition(status, window, transfer, tool)

    async def equip(
        self, position: tuple[int, int, int], *, timeout: float, requested_drop_id: int | None = None,
        require_harvest: bool = True, strict_drop: bool = False, _keep_equipped: bool = False,
        prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        async with self._equip_lock:
            return await self._equip(
                position, timeout=timeout, requested_drop_id=requested_drop_id, require_harvest=require_harvest,
                strict_drop=strict_drop, keep_equipped=_keep_equipped, prefer_held_on_tie=prefer_held_on_tie,
            )

    async def _equip(
        self, position: tuple[int, int, int], *, timeout: float, requested_drop_id: int | None = None,
        require_harvest: bool = True, strict_drop: bool = False, keep_equipped: bool = False,
        prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        blocks, inventory = self._blocks, self._inventory
        target = blocks.observed_block(position)
        rule = self._mining_rule(target, requested_drop_id=requested_drop_id, strict_drop=strict_drop)
        if rule is None:
            return None
        slots = self._available_inventory_slots(inventory.slots, for_write=True)
        ordinary = keep_equipped and requested_drop_id is None
        tool, full_fallback = self._rank_tools(target, rule, slots, require_harvest=require_harvest,
                                               keep_current=ordinary, prefer_held_on_tie=prefer_held_on_tie)
        if tool is None:
            return None
        if ordinary:
            slot = inventory.selected_slot if tool.slot is None else tool.slot
            item = slots.get(slot)
            if (item is not None and (tool.slot is not None or item.id == 0)
                    and inventory._has_confirmed_selection(slot, item)):
                return replace(tool, slot=slot)
        if full_fallback:
            epoch = blocks._mining_epoch
            selection = inventory.selection_revision
            item = slots[tool.slot]
            expected = _stack_snapshot(item)

            def require_fallback():
                if (inventory.selection_revision != selection or blocks._mining_epoch != epoch
                        or blocks.observed_block(position) != target or not self._current_occupied_inventory(inventory.slots)):
                    raise _InventoryMoveNotSubmitted("full harvest selection changed")
                self._require_slot_at_write(tool.slot, expected)

            try:
                await inventory.announce_equipment(tool.slot, item, _before_send=require_fallback)
                require_fallback()
            except _InventoryMoveNotSubmitted:
                return None
            return tool

        if not strict_drop or requested_drop_id is None:
            return await self._equip_tool(tool, slots, timeout=timeout)
        if tool.slot is None:
            return None
        epoch = blocks._mining_epoch
        item_id = int(slots[tool.slot].id)

        def before_write():
            if (blocks._mining_epoch != epoch or blocks.observed_block(position) != target
                    or self._mining_rule(target, requested_drop_id=requested_drop_id, strict_drop=True) != rule
                    or self._item_names.get(item_id) != tool.item_name):
                raise _InventoryMoveNotSubmitted("harvest target or drop tool changed")

        try:
            equipped = await self._equip_tool(tool, slots, timeout=timeout, before_write=before_write)
        except _InventoryMoveNotSubmitted:
            return None
        return (equipped if equipped is not None and self._has_equipped_drop_tool(target, equipped, requested_drop_id)
                else None)

    async def _equip_tool(
        self, tool: HarvestTool, slots: dict[int, object], *, timeout: float, confirmed: bool = False,
        before_slot_use: Callable[..., None] | None = None,
        before_write: Callable[[], None] | None = None,
        close_window=None, received: dict[int, HeldItemStack] | None = None,
    ) -> HarvestTool | None:
        inventory = self._inventory
        source = tool.slot
        if source is not None and source < 9:
            return await self._select(tool, source, slots[source], before_slot_use=before_slot_use,
                                      before_write=before_write)

        selected = inventory.selected_slot
        available = self._available_inventory_slots(slots, for_write=True)
        hotbar = sorted((slot for slot in range(9) if slot in available),
                        key=lambda slot: (slot != selected, slot))
        empty = next((slot for slot in hotbar if int(slots[slot].id) == 0), None)
        if source is None and empty is not None:
            return await self._select(tool, empty, slots[empty], before_slot_use=before_slot_use, before_write=before_write)
        if not hotbar:
            return None

        hotbar_slot = hotbar[0] if empty is None else empty
        if source is None:
            # Stow the current stack before selecting an empty hand.
            destination = next((slot for slot in range(9, _MAIN_INVENTORY_SIZE)
                                if slot in available and int(available[slot].id) == 0), None)
            if destination is None:
                return None
            source = hotbar_slot
        else:
            destination = hotbar_slot

        held = await self._transfer(
            source, destination, slots, hotbar_slot=hotbar_slot, timeout=timeout, confirmed=confirmed,
            before_slot_use=before_slot_use, before_write=before_write, close_window=close_window, received=received,
        )
        return await self._select(tool, hotbar_slot, held, before_slot_use=before_slot_use, before_write=before_write)

    def _matches_slot(self, slot: int, item) -> bool:
        inventory = self._inventory
        return (inventory._can_plan_main_slot_write(slot)
                and _same_slot(item, inventory.slots.get(slot))
                and _same_slot(item, inventory.item_or_empty(slot))
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(item)))

    def _require_slot_at_write(self, slot: int, expected: HeldItemStack | None) -> None:
        inventory = self._inventory
        if (not inventory._can_plan_main_slot_write(slot)
                or inventory._observed_stack(slot) != expected
                or _stack_snapshot(inventory.item_or_empty(slot)) != expected
                or not inventory._main_slot_agrees_with_equipment(slot, expected)):
            raise _InventoryMoveNotSubmitted(f"harvest inventory slot {slot} changed")

    async def _select(self, tool: HarvestTool, slot: int, item, *, before_slot_use=None, before_write=None) -> HarvestTool:
        if before_slot_use is not None:
            before_slot_use(slot)
        if before_write is not None:
            expected = _stack_snapshot(item)

            def require_selection():
                before_write()
                self._require_slot_at_write(slot, expected)

            require_selection()
            await self._inventory.announce_equipment(slot, item, _before_send=require_selection)
            require_selection()
            return replace(tool, slot=slot)

        if not self._matches_slot(slot, item):
            raise _HarvestEquipUnavailable(f"inventory slot {slot} changed before selecting the harvest tool")

        def require_equipment():
            if not self._matches_slot(slot, item):
                raise _HarvestEquipUnavailable(f"harvest equipment in slot {slot} changed before selection")

        await self._inventory.announce_equipment(slot, item, _before_send=require_equipment)
        if not self._matches_slot(slot, item):
            raise _HarvestEquipUnavailable(f"inventory slot {slot} changed while equipping the harvest tool")
        return replace(tool, slot=slot)

    async def _transfer(
        self, source: int, destination: int, slots: dict[int, object], *, hotbar_slot: int, timeout: float,
        confirmed: bool, before_slot_use: Callable[..., None] | None, before_write: Callable[[], None] | None,
        close_window=None, received: dict[int, HeldItemStack] | None = None,
    ):
        inventory = self._inventory
        containers = self._containers
        if close_window is None:
            close_window = containers.close_window
        owned_window = None
        expected = None if source == hotbar_slot else slots[source]
        check_receipt = confirmed or before_write is not None
        expected_stack = _stack_snapshot(expected) if check_receipt else None
        held = None
        source_after = None
        expected_slots = ({slot: _stack_snapshot(slots[slot]) for slot in (source, destination)}
                          if before_write is not None else {})

        def require_current_slots() -> None:
            before_write()
            for slot, snapshot in expected_slots.items():
                self._require_slot_at_write(slot, snapshot)

        def capture_held_stack() -> None:
            nonlocal held, source_after
            # Use the network ID from this response before later packets or window closure.
            held = inventory.slots.get(hotbar_slot)
            if received is not None:
                source_after = inventory._observed_stack(source)

        def remember_window(window: ContainerWindow) -> None:
            nonlocal owned_window
            owned_window = window

        failure = None
        try:
            window = containers.window
            if window is None:
                # BDS validates player stack requests against an active window.
                open_guard = {"_before_send": require_current_slots} if before_write is not None else {}
                window = await containers.open_inventory_screen(timeout=timeout, _on_observed=remember_window,
                                                                 **open_guard)
                if containers.window is not window:
                    if before_write is not None:
                        raise _InventoryMoveNotSubmitted("harvest inventory window changed")
                    raise _HarvestEquipUnavailable("player inventory window did not open")
            if before_slot_use is not None:
                before_slot_use(source, destination)

            def require_transfer_slots():
                for slot in (source, destination):
                    if not self._matches_slot(slot, slots[slot]):
                        raise _HarvestEquipUnavailable(f"inventory slot {slot} changed before harvest tool transfer")

            def require_transfer() -> None:
                require_current_slots()
                if containers.window is not window:
                    raise _InventoryMoveNotSubmitted("harvest inventory window changed")

            if before_write is not None:
                require_transfer()
            else:
                require_transfer_slots()

            at_write = require_transfer if before_write is not None else require_transfer_slots
            if int(slots[destination].id) == 0:
                response = await inventory.move_item(
                    source, destination, int(slots[source].stack_size), timeout=timeout,
                    _on_confirmed=capture_held_stack, _at_write=at_write,
                )
            else:
                response = await inventory.swap_items(
                    source, destination, timeout=timeout, _on_confirmed=capture_held_stack, _at_write=at_write,
                )
            if response.result.name != "SUCCESS":
                raise _HarvestEquipUnavailable(f"harvest tool transfer rejected: {response.result.name}")
            if (held is None or int(held.id) != (0 if expected is None else int(expected.id))
                    or (expected is not None and held.user_data_buffer != expected.user_data_buffer)):
                raise _HarvestEquipUnavailable(f"harvest tool transfer did not confirm inventory slot {hotbar_slot}")
            if check_receipt:
                correction = _receipt_slot(response, _PLAYER_CONTAINERS, hotbar_slot)
                if expected_stack is None:
                    net_id = None if correction is None else correction.item_stack_net_id
                    matched = correction is not None and correction.amount == 0 and (net_id is None or net_id.raw_id == 0)
                else:
                    matched = (correction is not None and correction.amount == expected_stack.count
                               and _stack_snapshot(held) == _receipt_stack(expected_stack, correction))
                if not matched:
                    raise _HarvestEquipUnavailable(
                        f"harvest tool transfer did not confirm inventory slot {hotbar_slot}",
                    )
            if received is not None:
                # Update the acquired slots only after both sides of the hotbar
                # move or swap were described by its matching verdict.
                correction = _receipt_slot(response, _PLAYER_CONTAINERS, source)
                previous = expected_slots[destination]
                if previous.item_id:
                    matched = (correction is not None and correction.amount == previous.count
                               and source_after == _receipt_stack(previous, correction))
                else:
                    net_id = None if correction is None else correction.item_stack_net_id
                    matched = (correction is not None and correction.amount == 0
                               and (net_id is None or net_id.raw_id == 0)
                               and source_after is not None and not source_after.item_id and not source_after.count)
                if not matched:
                    raise _HarvestEquipUnavailable(f"harvest tool transfer did not confirm inventory slot {source}")
                del received[source]
                if destination in received:
                    received[source] = source_after
                received[destination] = _stack_snapshot(held)
            return held
        except BaseException as error:
            failure = error
            raise
        finally:
            if owned_window is not None:
                try:
                    await close_window(timeout=timeout, _expected_window=owned_window)
                except Exception as error:
                    if failure is None or (before_write is not None and isinstance(failure, _InventoryMoveNotSubmitted)):
                        raise
                    failure.add_note(f"player inventory close failed: {error!r}")
