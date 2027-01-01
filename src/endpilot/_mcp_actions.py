"""Public observations and a single retained movement receipt per connection."""

import asyncio
import math
from collections import deque
from dataclasses import asdict
from time import time
from typing import Annotated, Any

from pydantic import Field, StrictBool, StrictInt

from ._mcp_scripts import Wait
from .anvil import _anvil_catalogue, _damage
from .bot import goto
from .inventory import _stack_snapshot
from .item_user_data import read_item_user_data
from .navigation import EditPolicy

Limit = Annotated[int, Field(strict=True, ge=1, le=128)]
# Homogeneous items keep the coordinate type visible to clients that ignore prefixItems.
_BlockPosition = Annotated[tuple[StrictInt, ...], Field(min_length=3, max_length=3)]
_SearchWeight = Annotated[float, Field(strict=True, ge=1, allow_inf_nan=False)]


def _include_signs(bot, rows):
    for row in rows:
        if (row["name"] or "").endswith(("_sign", ":sign")):
            sign = bot.observed_sign(row["position"])
            row["sign"] = None if sign is None else dict(
                front_text=sign.front_text, back_text=sign.back_text, waxed=sign.waxed,
            )


class Events:
    """Non-consuming history. Cursors advance across reconnects in this MCP process."""

    def __init__(self):
        self.cursor = 0
        self.history = deque(maxlen=256)
        self.changed = asyncio.Event()
        self.subscriptions = []
        self.health_task = None

    def add(self, event_type, **fields):
        self.cursor += 1
        self.history.append(dict(id=self.cursor, type=event_type, time=time(), **fields))
        self.changed.set()
        self.changed = asyncio.Event()

    def attach(self, bot):
        def text(event):
            kind = getattr(event.kind, "name", str(event.kind))
            self.add(
                "chat" if kind in ("CHAT", "WHISPER") or event.managed_chat else "text",
                message=event.message[:4096],
                author=event.author,
                kind=kind,
                params=event.params,
            )

        self.subscriptions.append(bot.subscribe_text(text))
        self.subscriptions.append(
            bot.subscribe_player_membership(lambda event: self.add(event.kind, name=event.player.name))
        )
        self.subscriptions.append(bot.subscribe_spawns(lambda kind: self.add(kind)))
        self.add("connected", name=bot.identity.name)
        self.health_task = asyncio.create_task(self._health(bot))

    async def _health(self, bot):
        previous = bot.health
        while bot.session_end is None:
            try:
                current = await bot.wait_for_health_update(timeout=60)
            except TimeoutError:
                continue
            except (ConnectionError, RuntimeError):
                return
            if current != previous:
                self.add("health", before=previous, after=current)
                if current <= 0 and (previous is None or previous > 0):
                    self.add("death")
                previous = current

    async def detach(self):
        if self.health_task:
            self.health_task.cancel()
            await asyncio.gather(self.health_task, return_exceptions=True)
            self.health_task = None
        for unsubscribe in self.subscriptions:
            unsubscribe()
        self.subscriptions.clear()
        self.add("released")

    async def events(
        self,
        types: list[str] | None = None,
        cursor: StrictInt | None = None,
        limit: Limit = 20,
        wait_seconds: Wait = 0,
    ) -> dict[str, Any]:
        """Recent chat, text, joined, left, health, death, respawn, connected or released events. Pass returned cursor for
        oldest unread matches. lost counts expired entries across all types. Wait at end of history."""
        if cursor is not None and not 0 <= cursor <= self.cursor:
            raise ValueError("invalid cursor for this server process")
        deadline = asyncio.get_running_loop().time() + wait_seconds
        while True:
            matches = [
                e
                for e in self.history
                if (cursor is None or e["id"] > cursor) and (not types or e["type"] in types)
            ]
            left = deadline - asyncio.get_running_loop().time()
            if matches or left <= 0:
                break
            try:
                async with asyncio.timeout(left):
                    await self.changed.wait()
            except TimeoutError:
                continue
        recent = cursor is None
        page = matches[-limit:] if recent else matches[:limit]
        more = not recent and len(matches) > limit
        return dict(
            cursor=page[-1]["id"] if more else self.cursor,
            lost=0 if recent else max(0, self.cursor - len(self.history) - cursor),
            events=page,
            more=more,
        )


def _item(bot, slot, item, details):
    name = bot.item_registry.name_for_id(int(item.id)) if bot.item_registry else None
    result = dict(slot=slot, name=name, item_id=int(item.id), count=int(item.stack_size))
    if details and item.id:
        stack = _stack_snapshot(item)
        if stack and stack.user_data_buffer:
            try:
                tags = read_item_user_data(stack.user_data_buffer)
                result.update(
                    custom_name=tags.get("display", {}).get("Name"), enchantments=tags.get("ench", [])
                )
                maximum = _anvil_catalogue()[0].get(name, {}).get("durability")
                if maximum:
                    result["durability"] = dict(
                        maximum=maximum, remaining=maximum - _damage(stack, tags, maximum)
                    )
            except (ValueError, TypeError, AttributeError):
                result["metadata_unknown"] = True
    return result


def _pose(bot):
    motion = bot.movement_state
    report = motion.position_observation
    return dict(
        feet_position=motion.feet_position,
        server_position=report.position if report else None,
        position_sequence=report.sequence if report else None,
        position_source=report.source if report else None,
    )


class PlayerActions:
    async def inventory(
        self, details: StrictBool = False, include_empty: StrictBool = False
    ) -> dict[str, Any]:
        """Observed inventory and equipment. Request details for known durability, name and enchantment data."""
        bot = self.connected_bot()
        slots = bot.inventory_slots
        armor = bot.armor_slots
        offhand = bot.offhand_item
        return dict(
            selected=bot.held_item.slot,
            observed_slots=len(slots),
            items=[_item(bot, i, s, details) for i, s in sorted(slots.items()) if include_empty or s.id],
            armor=[_item(bot, i, s, details) for i, s in sorted(armor.items()) if include_empty or s.id],
            observed_armor_slots=len(armor),
            offhand=_item(bot, "offhand", offhand, details) if offhand is not None else None,
        )

    async def entities(
        self,
        type: str | None = None,
        name: str | None = None,
        radius: Annotated[float, Field(ge=0)] | None = None,
        limit: Limit = 16,
    ) -> dict[str, Any]:
        """Nearest observed actors relative to predicted feet. Exact type (e.g. player) and name before limit.
        Player roster is separate from loaded actors and has no radius. Cached actors need not be visible."""
        bot = self.connected_bot()
        feet = bot.movement_state.feet_position
        kind = type if not type or ":" in type else "minecraft:" + type
        found = []
        for a in bot.observed_entities:
            if (kind and a.actor_type != kind) or (name and a.name != name):
                continue
            distance = math.dist(feet, a.position) if feet and a.position else None
            if radius is None or (distance is not None and distance <= radius):
                found.append((distance, a))
        found.sort(key=lambda pair: pair[0] if pair[0] is not None else math.inf)
        actors = []
        links = bot.vehicle_links if found else ()
        for d, a in found[:limit]:
            target = bot.observed_navigation_target(a.runtime_id)
            actors.append(
                dict(
                    entity_id=a.entity_id,
                    runtime_id=a.runtime_id,
                    actor_type=a.actor_type,
                    name=a.name,
                    position=a.position,
                    distance=round(d, 3) if d is not None else None,
                    navigation_feet=target.feet_position
                    if target and target.entity.entity_id == a.entity_id
                    else None,
                    rides=next(
                        (l.vehicle_entity_id for l in links if l.rider_entity_id == a.entity_id), None
                    ),
                    passengers=[l.rider_entity_id for l in links if l.vehicle_entity_id == a.entity_id],
                )
            )
        result = dict(entities=actors, total=len(found))
        if kind == "minecraft:player" or (not kind and name):
            roster = [
                dict(name=p.name, entity_id=p.entity_id)
                for p in bot.observed_players
                if not name or p.name == name
            ]
            result.update(roster=roster[:limit], roster_total=len(roster))
        return result

    async def observe(self, details: StrictBool = False) -> dict[str, Any]:
        """Predicted feet, vitals, held item, nearby cached actors and terrain. Details add last server report
        (protocol coordinates, possibly stale) and support evidence."""
        bot = self.connected_bot()
        motion = bot.movement_state
        feet = motion.feet_position
        cell = tuple(map(math.floor, feet)) if feet and all(map(math.isfinite, feet)) else None
        pitch, yaw = bot.rotation
        bounds = bot.dimension_bounds
        held = bot.held_item.slot
        slots = bot.inventory_slots
        nearby = await self.entities(limit=5)
        result = dict(
            player_id=bot.player_id,
            name=bot.identity.name,
            feet_position=feet,
            dimension=bounds.dimension_id if bounds else None,
            pitch=pitch,
            yaw=yaw,
            moving=motion.moving,
            health=bot.health,
            hunger=bot.hunger,
            held=_item(bot, held, slots[held], False) if held in slots else None,
            occupied=sum(bool(i.id) for i in slots.values()),
            observed_slots=len(slots),
            nearby=nearby["entities"],
            actor_count=nearby["total"],
            feet_cell=cell,
            below=bot.observed_block_name((cell[0], cell[1] - 1, cell[2])) if cell else None,
        )
        if details:
            result.update(
                _pose(bot),
                vitals=asdict(bot.vitals),
                server_on_ground=motion.on_ground,
                predicted_support_contact=motion.predicted_support_contact,
                dry_exits=bot.observed_dry_exits(cell) if cell else None,
            )
        return result

    async def blocks(
        self,
        positions: list[_BlockPosition] | None = None,
        name: str | None = None,
        radius: StrictInt = 16,
        limit: Limit = 16,
        layer: StrictInt = 0,
        timeout: float = 0,
    ) -> dict[str, Any]:
        """Provide positions as [x, y, z] integer triples or name for nearby search.
        Positions read the cache unless timeout > 0.
        Primary-layer signs include both texts and wax status in sign (null if unknown).
        Check observed or complete before inferring absence."""
        if (positions is None) == (name is None):
            raise ValueError("provide positions or name")
        if name is not None:
            if layer or timeout:
                raise ValueError("layer and timeout apply only to positions")
            bot = self.connected_bot()
            result = asdict(bot.find_blocks(name, radius=radius, limit=limit))
            _include_signs(bot, result["matches"])
            return result
        if not 1 <= len(positions) <= 512:
            raise ValueError("provide 1 to 512 positions")
        with self._connection_action() as bot:
            values = await bot.observe_blocks(positions, layer=layer, timeout=timeout)
            rows = [
                dict(
                    name=bot.observed_block_name(pos, layer=layer),
                    position=pos,
                    layer=layer,
                    observed=b is not None,
                    runtime_id=b.runtime_id if b else None,
                    is_air=b.is_air if b else None,
                )
                for pos, b in zip(positions, values, strict=True)
            ]
            if layer == 0:
                _include_signs(bot, rows)
            return {"blocks": rows}

    @property
    def moving(self):
        return self._movement is not None and not self._movement.done()

    async def navigate(
        self,
        x: StrictInt,
        y: StrictInt,
        z: StrictInt,
        ticks: StrictInt = 160,
        timeout: float = 15,
        allow_dig: StrictBool = False,
        allow_place: StrictBool = False,
        edit_heuristic_weight: _SearchWeight = 1.0,
        detour_heuristic_weight: _SearchWeight = 3.0,
        edit_policy: EditPolicy = "avoid",
        wait_seconds: Wait = 2,
    ) -> dict[str, Any]:
        """Navigate to a feet cell. Waiting never cancels movement. Inspect status().movement and
        motion_outcome for release evidence. Terrain edits require explicit permission."""
        bot = self.connected_bot()
        if self.moving or self.extension_busy():
            raise RuntimeError("another action owns movement")
        target = (x, y, z)
        receipt = dict(state="running", target=target)

        async def travel():
            try:
                r = await goto(
                    bot,
                    x,
                    y,
                    z,
                    ticks=ticks,
                    timeout=timeout,
                    allow_dig=allow_dig,
                    allow_place=allow_place,
                    edit_heuristic_weight=edit_heuristic_weight,
                    detour_heuristic_weight=detour_heuristic_weight,
                    edit_policy=edit_policy,
                )
                receipt.update(
                    state="stopped" if r.status == "stopped" else "finished",
                    status=r.status,
                    reason=r.reason,
                    motion_outcome=r.motion_outcome,
                    submitted_frames=r.frames,
                    expanded=r.expanded,
                    stand_position=r.stand_position,
                    matches=[asdict(a) for a in r.matches],
                    edit_receipts=[asdict(a) for a in r.edit_receipts],
                    input_release_unconfirmed=r.input_release_unconfirmed,
                    mining_release_unconfirmed=r.mining_release_unconfirmed,
                )
            except asyncio.CancelledError as error:
                edits = getattr(error, "navigation_edit_receipts", None)
                receipt.update(
                    state="cancelled", edit_receipts=None if edits is None else [asdict(a) for a in edits]
                )
            except Exception as error:
                receipt.update(state="failed", reason=str(error), error_type=type(error).__name__)
            finally:
                if bot.session_end is None:
                    receipt.update(_pose(bot))

        self._receipt = receipt
        self._movement = asyncio.create_task(travel())
        return await self.movement_status(wait_seconds)

    async def movement_status(self, wait_seconds):
        task = self._movement
        receipt = self._receipt
        if task is None:
            return None
        if wait_seconds and not task.done():
            await asyncio.wait([task], timeout=wait_seconds)
        if task.cancelled():
            return dict(receipt, state="cancelled")
        if task.done():
            task.result()
            return dict(receipt)
        return dict(receipt, **_pose(self.connected_bot()))

    async def stop_movement(self) -> dict[str, Any]:
        """Stop EP navigation. A terminal receipt remains available until the next navigation."""
        async with self._lifecycle:
            if self._movement is None:
                return {"state": "idle"}
            if self.moving:
                await self.connected_bot().stop_moving()
                await self._cancel_movement()
            return await self.movement_status(0)

    async def _cancel_movement(self):
        task = self._movement
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
