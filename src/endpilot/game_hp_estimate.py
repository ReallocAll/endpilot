"""Read-only estimate for observed Bedrock actors and terrain."""

from dataclasses import dataclass
from math import floor, isfinite
from typing import TYPE_CHECKING

from ._game_hp_armor import damage_after_armor, vanilla_armor_values
from .block_raycast import _UNIT_BOX
from .creative_inventory import _effective_game_mode
from .entity_view import (
    _COW, _PIG, _PLAYER, _SHEEP, _STANDING_CURSOR_SIZES, _cursor_pose, _idle_ground_cursor_velocity, _player_flag,
)
from .explosion_damage import _COLLISION_LIMITS, _estimate_game_base_damage, _float32
from .item_user_data import read_item_user_data

if TYPE_CHECKING:
    from .client import Client


# The standing position on the wire includes the player Y reference and its epsilon.
_STANDING_Y_OFFSET = 1.62001
_TNT_STRENGTH = 4.0
_STANDING_PLAYER_SIZE = (_float32(0.6), _float32(1.8))
_IRON_GOLEM = "minecraft:iron_golem"
_RAW_MOB_RADIUS_RANGE = (0.25, 2.0)
_IRON_GOLEM_RADIUS_RANGE = (0.75, 2.0)
_RAW_MOB_MAX_HEALTH = {_COW: 10, _PIG: 10, _SHEEP: 8, _IRON_GOLEM: 100}


@dataclass(frozen=True, slots=True)
class TntDamageEstimate:
    """Observed primed TNT position and approximate damage before mitigation."""

    center: tuple[float, float, float]
    base_damage: float


def _standing_feet(position):
    x, y, z = position
    return x, _float32(y - _STANDING_Y_OFFSET), z


def _local_target(movement, state, binding):
    if movement.observed_feet_position is None or movement._reports.observed_ground is not True:
        return None
    flags = binding.ActorFlags
    if any(movement._actor_flag(flag) is not False for flag in
           (flags.SNEAKING, flags.RIDING, flags.GLIDING, flags.SWIMMING, flags.SLEEPING, flags.CRAWLING)):
        return None
    if None in state._collision_size:
        return None
    return _standing_feet(movement.position), state._collision_size


def _remote_target(entities, state, binding, *, require_grounded_move=False):
    if state is None or state.actor_type != _PLAYER or entities.actors.actor_instance(state.runtime_id) is None:
        return None
    runtime_id = state.runtime_id
    feet, standing = entities.actors._cursor_feet(state, binding)
    if not standing or entities.actors.live[runtime_id].unlisted_since is not None:
        return None
    view = entities.actors.player_view(runtime_id)
    body = entities.actors.cursor_body_for(runtime_id)
    if view is None or body is None or None in body.size or _player_flag(view.flags, binding.ActorFlags.SNEAKING):
        return None
    # AddPlayer announces feet directly but has no on-ground bit. For a MovePlayer
    # anchor, _cursor_feet already requires a grounded ordinary move.
    from_spawn = feet == state.position
    if require_grounded_move:
        if (from_spawn or body.size != _STANDING_PLAYER_SIZE or body.scale != 1.0
                or not _cursor_pose(body, binding, standing=True)):
            return None
        x, wire_y, z = state.position
        if not isfinite(wire_y):
            return None
        floor_y = round(wire_y - _STANDING_Y_OFFSET)
        # Confirm the full-block plane against the encoded height before using it.
        if _float32(floor_y + _STANDING_Y_OFFSET) != wire_y:
            return None
        feet = x, float(floor_y), z
    elif not from_spawn:
        feet = _standing_feet(state.position)
    return feet, body.size


def _armor_totals(inventory, registry, *, enchantment_type=None):
    if inventory is None:
        return None
    observed = inventory._observed_damage_equipment()
    if observed is None:
        return None
    armor, hands = observed
    equipment = (*armor, *hands)
    multiplier = 1.0
    for slot, item in enumerate(equipment):
        if item.item_id == 0:
            continue
        name = None if registry is None else registry.name_for_id(item.item_id)
        if name is None or not name.startswith("minecraft:") or name == "minecraft:shield":
            return None
        try:
            data = read_item_user_data(item.user_data_buffer, _strict_enchantments=enchantment_type is not None)
        except ValueError:
            return None
        if data.get("StoredEnchantments", []) != []:
            return None
        entries = data.get("ench", [])
        if entries == []:
            continue
        if (enchantment_type is None or data.keys() != {"ench"} or slot != 1
                or name != "minecraft:iron_chestplate" or item.count != 1
                or any(other.item_id for index, other in enumerate(equipment) if index != slot)):
            return None
        if entries == [{"id": int(enchantment_type.PROTECTION), "lvl": 3}]:
            multiplier = 0.88
        elif entries == [{"id": int(enchantment_type.BLAST_PROTECTION), "lvl": 3}]:
            multiplier = 0.76
        else:
            return None
    armor_points = toughness = 0
    for slot, (item, suffix) in enumerate(zip(armor, ("_helmet", "_chestplate", "_leggings", "_boots"), strict=True)):
        if item.item_id == 0:
            continue
        name = registry.name_for_id(item.item_id)
        if not (name.endswith(suffix) or (slot == 1 and name == "minecraft:elytra")):
            return None
        values = vanilla_armor_values(registry, item.item_id, protocol=2225)
        if values is None:
            return None
        armor_points += values[0]
        toughness += values[1]
    return armor_points, toughness, multiplier


def _explosion_session(bot):
    session = bot._session
    if (bot.protocol.number != 2225 or session is None or not session.spawned
            or bot.session_end is not None or bot.is_changing_dimension):
        return None
    return session


def _base_damage(target, blocks, center, radius, *, distance_offset=0.0):
    if target is None:
        return None
    feet, (width, height) = target
    half = (width / 2, height / 2, width / 2)
    aabb_center = (feet[0], _float32(feet[1] + half[1]), feet[2])

    def collision_at(position):
        boxes = blocks._explosion_collision_at(position)
        return ((), _COLLISION_LIMITS) if boxes is None else (boxes, None)

    return _estimate_game_base_damage(feet, aabb_center, half, center, radius, collision_at,
                                      distance_offset=distance_offset)


def _verified_normal_overworld(bot, session):
    return (session.reported_server_version == "1.26.66" and not session.has_custom_blocks
            and bot._live.blocks.dimension_id == 0
            and bot.world_difficulty == int(bot.protocol.binding.Difficulty.NORMAL))


def _has_standing_support(blocks, feet):
    x, y, z = feet
    return (all(map(isfinite, feet)) and floor(y) == y
            and blocks._explosion_collision_at((floor(x), int(y) - 1, floor(z))) == (_UNIT_BOX,))


def _raw_mob_damage(bot, session, state, center, radius):
    min_radius, max_radius = _IRON_GOLEM_RADIUS_RANGE if state.actor_type == _IRON_GOLEM else _RAW_MOB_RADIUS_RANGE
    if not min_radius <= radius <= max_radius:
        return None
    return _standing_mob_base_damage(bot, session, state, center, radius)


def _standing_mob_base_damage(bot, session, state, center, radius):
    blocks, binding = bot._live.blocks, bot.protocol.binding
    actor_type = state.actor_type
    if not _verified_normal_overworld(bot, session):
        return None
    entities = bot._live.entities
    if entities.actors._is_local_actor(state):
        return None
    body = entities.actors.cursor_body_for(state.runtime_id)
    feet, standing = entities.actors._cursor_feet(state, binding)
    if (not standing or feet is None or body is None or body.size != _STANDING_CURSOR_SIZES[actor_type]
            or body.scale != 1.0 or body.on_ground is False or not _idle_ground_cursor_velocity(state.reported_velocity)
            or any(_player_flag(body.flags, flag) for flag in (binding.ActorFlags.EATING, binding.ActorFlags.ONFIRE))
            or state.visible_effects_value != 0 or state.status_effects):
        return None
    if actor_type in (_COW, _PIG):
        instance = entities.actors.actor_instance(state.runtime_id)
        if instance is None or instance.climate_variant != 0:  # Temperate on stock 1.26.66.
            return None
        # The cow cursor may retain a position after a partial forced move. Use the stricter feet reference.
        if actor_type == _COW and not instance.cow_view_feet_known:
            return None
    if actor_type == _IRON_GOLEM and not any(
        item.name == "minecraft:absorption" and item.current_value == 0 for item in state.attributes
    ):
        return None
    expected_health = _RAW_MOB_MAX_HEALTH[actor_type]
    if not any(item.name == "minecraft:health" and 0 < item.current_value <= item.max_value == expected_health
               for item in state.attributes):
        return None
    # Grounded spawn packets can omit an on-ground bit. Require an observed standing plane.
    if not _has_standing_support(blocks, feet):
        return None
    return _base_damage((feet, body.size), blocks, center, radius, distance_offset=body.size[0] / 2)


def _remote_player_tnt_base_damage(bot, session, state, center):
    entities, binding = bot._live.entities, bot.protocol.binding
    if not _verified_normal_overworld(bot, session) or entities.actors._is_local_actor(state):
        return None
    target = _remote_target(entities, state, binding, require_grounded_move=True)
    if target is None:
        return None
    view = entities.actors.player_view(state.runtime_id)
    mode = None if view is None else view.game_mode
    default = None if bot._live.creative is None else bot._live.creative._default_mode
    if (_effective_game_mode(mode, default) != binding.GameType.SURVIVAL
            or not _has_standing_support(bot._live.blocks, target[0])):
        return None
    return _base_damage(target, bot._live.blocks, center, _TNT_STRENGTH)


def _estimate_tnt_base_damage(
    bot: "Client", tnt_runtime_id: int, *, target_runtime_id: int | None = None,
) -> TntDamageEstimate | None:
    if type(tnt_runtime_id) is not int or (target_runtime_id is not None and type(target_runtime_id) is not int):
        return None
    session = _explosion_session(bot)
    if session is None:
        return None
    entities = bot._live.entities
    tnt = entities.get(tnt_runtime_id)
    if tnt is None or tnt.actor_type != "minecraft:tnt":
        return None
    center = tnt.position
    if target_runtime_id is None or target_runtime_id == session.player_id:
        target = _local_target(bot._live.movement, bot._live.player_state, bot.protocol.binding)
        damage = _base_damage(target, bot._live.blocks, center, _TNT_STRENGTH)
    else:
        target = entities.get(target_runtime_id)
        if target is None or not tnt.entity_id or entities.actors.actor_instance(tnt_runtime_id) is None:
            return None
        if target.actor_type in (_PIG, _IRON_GOLEM):
            damage = _standing_mob_base_damage(bot, session, target, center, _TNT_STRENGTH)
        elif target.actor_type == _PLAYER:
            damage = _remote_player_tnt_base_damage(bot, session, target, center)
        else:
            return None
    return None if damage is None else TntDamageEstimate(center, damage)


def _mitigate_local_explosion_damage(bot: "Client", damage: float, *, enchantment_type=None) -> float | None:
    state, binding = bot._live.player_state, bot.protocol.binding
    if (bot.game_mode != binding.GameType.SURVIVAL or state.health is None
            or not isfinite(state.health) or state.health <= 0
            or state.absorption != 0 or state.status_effects()):
        return None
    totals = _armor_totals(bot._live.inventory, bot._session.item_registry, enchantment_type=enchantment_type)
    if totals is None:
        return None
    armor_points, toughness, multiplier = totals
    return damage_after_armor(damage, armor_points, toughness) * multiplier


def _estimate_tnt_damage(bot: "Client", tnt_runtime_id: int) -> float | None:
    estimate = _estimate_tnt_base_damage(bot, tnt_runtime_id)
    if estimate is None:
        return None
    if estimate.base_damage == 0:
        return 0.0
    if bot.world_difficulty not in (0, 1, 2, 3):
        return None
    return _mitigate_local_explosion_damage(bot, estimate.base_damage)


def _estimate_sourceless_explosion_damage(
    bot: "Client", center: tuple[float, float, float], radius: float, *,
    target_runtime_id: int | None, raw: bool,
) -> float | None:
    if target_runtime_id is not None and type(target_runtime_id) is not int:
        raise TypeError("target_runtime_id must be an int or None")
    if type(raw) is not bool:
        raise TypeError("raw must be a bool")
    session = _explosion_session(bot)
    if session is None:
        return None
    state, binding = bot._live.player_state, bot.protocol.binding
    local = target_runtime_id is None or target_runtime_id == session.player_id
    if local:
        target = _local_target(bot._live.movement, state, binding)
    else:
        actor = bot._live.entities.get(target_runtime_id)
        if raw and actor is not None and actor.actor_type in _RAW_MOB_MAX_HEALTH:
            return _raw_mob_damage(bot, session, actor, center, radius)
        target = _remote_target(bot._live.entities, actor, binding)
    damage = _base_damage(target, bot._live.blocks, center, radius)
    if raw or damage is None or damage == 0:
        return damage
    if not local or bot.world_difficulty not in (0, 1, 2, 3):
        return None
    enchantment_type = None
    if _verified_normal_overworld(bot, session):
        enchantment_type = binding.Enchant.Type
    return _mitigate_local_explosion_damage(bot, damage, enchantment_type=enchantment_type)
