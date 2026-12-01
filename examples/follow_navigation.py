"""Follow an observed player or ordinary villager with SDK navigation."""

import argparse
import asyncio
import json
from contextlib import ExitStack
from math import dist, floor, hypot, isfinite

from endpilot import Bot, EntityNearGoal, NavigationCosts, NavigationRules

_PLAYER = "minecraft:player"
_VILLAGER = "minecraft:villager_v2"
_DEFAULT_RULES = {
    "allow_swimming": True,
    "allow_sprinting": True,
    "allow_parkour": True,
    "max_digs": 0,
    "max_placements": 0,
    "allow_open_doors": False,
    "open_passages": (),
    "pressure_passages": (),
}


def _rules(overrides):
    if isinstance(overrides, NavigationRules):
        return overrides
    values = _DEFAULT_RULES | dict(overrides or {})
    if isinstance(values.get("costs"), dict):
        values["costs"] = NavigationCosts(**values["costs"])
    return NavigationRules(**values)


async def main(bot, *, player=None, entity_type=None, radius=2.0,
               ticks=200, timeout=15.0, rules=None):
    """Follow one target across navigation rounds using an already connected bot."""
    if (player is None) == (entity_type is None):
        raise ValueError("choose either a player name or an entity type")
    if player is not None and (not isinstance(player, str) or not player.strip()):
        raise ValueError("expected a nonempty player name")
    if entity_type is not None and entity_type not in ("villager", _VILLAGER):
        raise ValueError(f"supported entity type: {_VILLAGER}")
    if type(ticks) is not int or ticks <= 0 or not isfinite(timeout) or timeout <= 0:
        raise ValueError("ticks and timeout must be positive and finite")
    # Use the same radius validation as the actual navigation goal.
    radius = EntityNearGoal(1, radius).radius
    rules = _rules(rules)

    wake = asyncio.Event()
    ended = asyncio.get_running_loop().create_future()
    selected = None
    player_uuid = None
    target_visible = False
    replacement_reason = None
    pending_player_runtimes = set()
    last_motion = {}
    changed = set()
    window = None
    round_pending = False
    block_updates = set()
    coverage_updates = set()
    parked = False
    waiting = None
    tasks = []

    def result(reason, detail=None):
        return {"reason": reason, "detail": detail, "entity_id": selected.entity_id if selected is not None else None}

    def finish(reason, detail=None):
        if not ended.done():
            ended.set_result(result(reason, detail))
            wake.set()

    def signal(kind):
        changed.add(kind)
        wake.set()

    def report_wait(reason, message):
        nonlocal waiting
        if waiting != reason:
            print(message, flush=True)
            waiting = reason

    def interested(entity):
        if not entity.entity_id:
            return False
        if selected is None:
            if player is not None:
                return entity.actor_type == _PLAYER and entity.name == player
            return entity.actor_type == _VILLAGER
        if entity.entity_id == selected.entity_id:
            return True
        return player is not None and not target_visible and entity.actor_type == _PLAYER

    def lifecycle(event):
        nonlocal target_visible, replacement_reason
        entity = event.entity
        if selected is not None and (entity.entity_id, entity.runtime_id) == (selected.entity_id, selected.runtime_id):
            if event.kind == "left":
                target_visible = False
                if event.reason == "roster_removed":
                    finish("target_disconnected")
                elif event.reason == "identity_invalidated" or (player is None and event.reason == "replaced"):
                    finish("identity_unconfirmed", event.reason)
                elif event.reason == "replaced":
                    replacement_reason = event.reason
        if interested(entity):
            last_motion.pop(entity.runtime_id, None)
            signal("lifecycle")

    def player_list(changes):
        # The roster can establish an ID for an AddPlayer already in the actor cache.
        if selected is None or any(str(change.uuid) == player_uuid for change in changes):
            signal("player_list")

    def movement(event):
        entity = event.entity
        if ((selected is None and interested(entity)) or
                (selected is not None and entity.entity_id == selected.entity_id) or
                entity.runtime_id in pending_player_runtimes):
            current = (tuple(entity.position), event.on_ground)
            previous = last_motion.get(entity.runtime_id)
            last_motion[entity.runtime_id] = current
            if previous is not None and previous[0] != current[0]:
                signal("target_moved")
            elif previous is None or (previous[1] is not None and previous[1] != current[1]):
                signal("target")

    def health(event):
        entity = event.entity
        if (selected is not None and entity.actor_type == selected.actor_type
                and (entity.entity_id, entity.runtime_id) == (selected.entity_id, selected.runtime_id)):
            finish("target_died")

    def nearby_block(position):
        x, y, z = window
        bx, by, bz = position
        return (abs(bx - x) <= rules.search_radius + 1 and abs(bz - z) <= rules.search_radius + 1
                and abs(by - y) <= rules.vertical_radius + 2)

    def nearby_column(column):
        x, _, z = window
        cx, cz = column
        radius = rules.search_radius + 1
        return (x - radius) // 16 <= cx <= (x + radius) // 16 and (z - radius) // 16 <= cz <= (z + radius) // 16

    def block_change(event):
        if event.dimension_id != dimension or parked:
            return
        position = tuple(event.after.position)
        if round_pending:
            block_updates.add(position)
        elif window is not None and nearby_block(position):
            signal("terrain")

    def coverage(event):
        if event.coverage.dimension_id != dimension or parked:
            return
        column = tuple(event.coverage.column)
        if round_pending:
            coverage_updates.add(column)
        elif window is not None and nearby_column(column):
            signal("terrain")

    def session_end(event):
        finish("disconnected", event.reason_name or event.kind)

    async def watch(wait, reason):
        try:
            await wait(timeout=None)
        except ConnectionError:
            event = bot.session_end
            if event is None:
                finish("disconnected")
            else:
                session_end(event)
        else:
            finish(reason)

    def find_target(origin):
        entities = bot.observed_entities
        pending_player_runtimes.clear()
        if selected is not None:
            for entity in entities:
                if entity.entity_id != selected.entity_id:
                    continue
                if entity.actor_type != selected.actor_type:
                    finish("identity_unconfirmed", replacement_reason)
                    return None
                current = bot.observed_navigation_target(entity.runtime_id)
                if current is None or current.entity.entity_id != entity.entity_id:
                    break
                if current.entity.actor_type != selected.actor_type:
                    finish("identity_unconfirmed", replacement_reason)
                    return None
                if player is not None and current.player_uuid != player_uuid:
                    finish("identity_unconfirmed", replacement_reason)
                    return None
                return current
            if player is None:
                return None

        candidates = []
        for entity in entities:
            if selected is None:
                if not interested(entity):
                    continue
            elif entity.actor_type != _PLAYER or entity.entity_id == selected.entity_id:
                continue
            current = bot.observed_navigation_target(entity.runtime_id)
            if (current is None or current.entity.entity_id != entity.entity_id
                    or current.entity.actor_type != entity.actor_type):
                if selected is not None:
                    pending_player_runtimes.add(entity.runtime_id)
                continue
            if player is not None:
                if current.player_uuid is None:
                    continue
                if selected is None and current.entity.name != player:
                    continue
                if selected is not None and current.player_uuid != player_uuid:
                    continue
            candidates.append(current)
        if player is not None and len(candidates) > 1:
            finish("identity_unconfirmed", replacement_reason)
            return None
        return min(candidates, key=lambda target: (dist(origin, target.feet_position), target.entity.entity_id),
                   default=None)

    async def navigate(goal):
        action = asyncio.create_task(bot.navigate(goal, rules=rules, follow=True, ticks=ticks, timeout=timeout))
        try:
            await asyncio.wait((action, ended), return_when=asyncio.FIRST_COMPLETED)
            return None if ended.done() else action.result()
        finally:
            if not action.done():
                action.cancel()
            await asyncio.gather(action, return_exceptions=True)

    try:
        with ExitStack() as subscriptions:
            subscriptions.callback(bot.subscribe_session_end(session_end))
            if (closed := bot.session_end) is not None:
                session_end(closed)
                return ended.result()
            if bot.is_dead:
                return result("bot_died")
            bounds = bot.dimension_bounds
            if bounds is None or bot.is_changing_dimension:
                return result("dimension_unconfirmed")
            dimension = bounds.dimension_id
            subscriptions.callback(bot.subscribe_entity_lifecycle(lifecycle))
            subscriptions.callback(bot.subscribe_entity_movement(movement))
            if player is not None:
                subscriptions.callback(bot.subscribe_player_list_updates(player_list, action="add"))
            subscriptions.callback(bot.subscribe_entity_health_events(health, kind="death"))
            subscriptions.callback(bot.subscribe_block_changes(block_change))
            subscriptions.callback(bot.subscribe_column_coverage(coverage))
            tasks.append(asyncio.create_task(watch(bot.wait_for_death, "bot_died")))
            tasks.append(asyncio.create_task(watch(bot.wait_for_dimension_change, "dimension_changed")))

            while not ended.done():
                wake.clear()
                changed.clear()
                own = bot.movement_state
                origin = own.feet_position
                if origin is None:
                    return result("position_unconfirmed")
                target = find_target(origin)
                if ended.done():
                    break
                target_visible = target is not None
                if target is None:
                    parked = False
                    window = None
                    report_wait("target", "Waiting for a confirmed observation of the target")
                    await wake.wait()
                    continue

                entity, feet = target.entity, target.feet_position
                if selected is None:
                    player_uuid = target.player_uuid
                    print(f"Following {entity.name or entity.actor_type} (entity {entity.entity_id})", flush=True)
                if selected is None or (entity.entity_id, entity.runtime_id) != (selected.entity_id, selected.runtime_id):
                    last_motion.clear()
                    last_motion[entity.runtime_id] = (tuple(entity.position), None)
                    parked = False
                selected = entity
                replacement_reason = None
                window = tuple(map(floor, origin))
                if parked and not own.moving and own.on_ground and dist(origin, feet) <= radius:
                    report_wait("reached", f"Reached {origin}, {dist(origin, feet):.2f} blocks from the target")
                    await wake.wait()
                    continue

                parked = False
                goal = EntityNearGoal(selected.entity_id, radius=radius,
                                      expected_actor_type=selected.actor_type, expected_player_uuid=player_uuid)
                round_pending = True
                block_updates.clear()
                coverage_updates.clear()
                outcome = await navigate(goal)
                if outcome is None:
                    break
                if outcome.status in ("stopped", "rejected"):
                    return result(outcome.status, outcome.reason)
                if outcome.status == "reached":
                    round_pending = False
                    waiting = None
                    parked = True
                    continue

                settled = bot.movement_state.feet_position
                round_pending = False
                if settled is not None:
                    window = tuple(map(floor, settled))
                    # A short round can end mid-route, including on a detour away from the goal.
                    if (outcome.status == "budget" and outcome.frames > 0 and outcome.reason is None
                            and hypot(settled[0] - origin[0], settled[2] - origin[2]) > 0.05):
                        continue
                # Test terrain from the whole round against the latest stance.
                # The navigation search window may have advanced since the round began.
                if any(map(nearby_block, block_updates)) or any(map(nearby_column, coverage_updates)):
                    continue
                if changed:
                    continue
                report_wait(outcome.status, f"Waiting for a route ({outcome.status})")
                await wake.wait()
            return ended.result()
    except ConnectionError:
        event = bot.session_end
        detail = (event.reason_name or event.kind) if event is not None else None
        return result("disconnected", detail)
    except asyncio.CancelledError:
        print("Follow cancelled", flush=True)
        raise
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_local(args):
    bot = Bot(args.name)
    try:
        await bot.join_raknet(args.host, args.port)
        await bot.wait_for_position_sync()
        print(await main(
            bot, player=args.player, entity_type=args.entity_type, radius=args.radius,
            ticks=args.ticks, timeout=args.timeout, rules=args.rules,
        ), flush=True)
    finally:
        await bot.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--player", help="Exact player name")
    target.add_argument("--entity-type", choices=("villager", _VILLAGER))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19132)
    parser.add_argument("--name", default="EndPilotFollower")
    parser.add_argument("--radius", type=float, default=2.0)
    parser.add_argument("--ticks", type=int, default=200, help="Input budget per navigation round")
    parser.add_argument("--timeout", type=float, default=15.0, help="Timeout in seconds per navigation round")
    parser.add_argument("--rules", type=json.loads, help="JSON object overriding default navigation rules")
    try:
        asyncio.run(_run_local(parser.parse_args()))
    except KeyboardInterrupt:
        pass
