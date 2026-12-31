"""MCP tools for the currently owned player, separate from login and account lifecycle."""

import asyncio
import math
from dataclasses import asdict, dataclass
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import Field, StrictBool, StrictInt

from .blocks import BlockChange
from .bot import goto
from .client import Client
from .inventory import HeldItemStack
from .navigation import EditPolicy, BlockInteractionGoal, BlockInteractionMatch, BlockRef, FootGoal, NavigationResult, NavigationRules


class _NavigationBlockRef(TypedDict):
    __pydantic_config__ = {"strict": True, "extra": "forbid"}

    dimension: int | str
    pos: list[int]


_NavigationPosition = list[int] | _NavigationBlockRef


_SearchWeight = Annotated[float, Field(strict=True, ge=1, allow_inf_nan=False)]


class _NavigationOptions(TypedDict, total=False):
    __pydantic_config__ = {"strict": True, "extra": "forbid"}

    all_actions: bool
    allow_swimming: bool
    allow_sprinting: bool
    allow_parkour: bool
    allow_tower: bool
    max_ledge_drop: int | None
    edit_policy: EditPolicy
    allow_open_doors: bool
    max_digs: int | None
    max_placements: int | None
    dig_blocks: list[str] | None
    support_block: str | None
    open_passages: list[_NavigationPosition]
    excluded_passages: list[_NavigationPosition]
    pressure_passages: list[list[_NavigationPosition]]
    protected_digs: list[_NavigationPosition]


def _navigation_position(value: _NavigationPosition) -> tuple[int, ...] | BlockRef:
    if isinstance(value, dict):
        return BlockRef(dimension=value["dimension"], pos=tuple(value["pos"]))
    return tuple(value)


def _interaction_rules(search_radius: int, vertical_radius: int, max_expansions: int,
                       options: _NavigationOptions | None) -> NavigationRules:
    changes = dict(options or {})
    make_rules = NavigationRules.all_actions if changes.pop("all_actions", False) else NavigationRules
    for name in ("open_passages", "excluded_passages", "protected_digs"):
        if name in changes:
            changes[name] = tuple(map(_navigation_position, changes[name]))
    if "pressure_passages" in changes:
        changes["pressure_passages"] = tuple(tuple(map(_navigation_position, pair))
                                             for pair in changes["pressure_passages"])
    return make_rules(search_radius=search_radius, vertical_radius=vertical_radius,
                      max_expansions=max_expansions, **changes)


class _BlockSnapshot(TypedDict):
    name: str | None
    position: tuple[int, int, int]
    layer: int
    observed: bool
    runtime_id: int | None
    is_air: bool | None


class _StackSnapshot(TypedDict):
    item_id: int
    count: int
    aux_value: int
    net_id: int | None
    block_runtime_id: int
    user_data_hex: str


class _InventoryChange(TypedDict):
    before: _StackSnapshot
    after: _StackSnapshot


class _PlacementReport(TypedDict):
    dimension_id: int
    target: tuple[int, int, int]
    slot: int
    submitted: bool | None
    reason: str
    world_change: BlockChange | None
    inventory_change: _InventoryChange | None


class _PlanCost(TypedDict):
    numerator: int
    denominator: int


class _InteractionPlan(TypedDict):
    target: tuple[int, int, int]
    dimension_id: int
    start: tuple[int, int, int] | None
    status: str
    nodes: tuple[tuple[int, int, int], ...]
    endpoint: tuple[int, int, int] | None
    matches: tuple[BlockInteractionMatch, ...]
    cost: _PlanCost | None
    expanded: int


class _InteractionStart(TypedDict):
    started: bool
    action: str
    target: tuple[int, int, int]
    requested_frames: int


class _SectionRequest(TypedDict):
    requested: bool
    position: tuple[int, int, int]


@dataclass(slots=True)
class _MovementAction:
    owner: Client
    task: asyncio.Task[int | NavigationResult]
    goal: BlockInteractionGoal | FootGoal | None = None

    @property
    def kind(self):
        return "navigate_to" if isinstance(self.goal, FootGoal) else "block_interaction"


def _stack_snapshot(stack: HeldItemStack) -> _StackSnapshot:
    return {"item_id": stack.item_id, "count": stack.count, "aux_value": stack.aux_value,
            "net_id": stack.net_id, "block_runtime_id": stack.block_runtime_id,
            "user_data_hex": stack.user_data_buffer.hex()}


class _Update(TypedDict):
    position: tuple[int, int, int]
    runtime_id: int
    layer: int


class _Window(TypedDict):
    container_id: int
    container_type: str
    position: tuple[int, int, int] | None
    entity_unique_id: int
    session_id: int | None
    title: str | None


class _Match(TypedDict):
    position: tuple[int, int, int]
    name: str | None
    runtime_id: int | None
    distance_squared: int


class _Search(TypedDict):
    center: tuple[int, int, int]
    dimension_id: int
    matches: list[_Match]
    complete: bool


class _Item(TypedDict):
    slot: int
    item_id: int
    name: str | None
    count: int


class _Inventory(TypedDict):
    slots: list[_Item]


class _Actor(TypedDict):
    entity_id: int
    navigation_feet: tuple[float, float, float] | None
    runtime_id: int
    actor_type: str
    name: str | None
    position: tuple[float, float, float]


class _Actors(TypedDict):
    entities: list[_Actor]
    total: int


class _Overview(TypedDict):
    items: list[_Item]
    observed_slots: int
    nearest_entity: _Actor | None
    feet_cell: tuple[int, int, int] | None
    dry_exits: tuple[tuple[int, int, int], ...] | None


class _Player(TypedDict):
    player_id: int
    feet_position: tuple[float, float, float] | None
    position_sequence: int | None
    position: tuple[float, float, float] | None
    position_source: str | None
    moving: bool
    server_on_ground: bool | None
    predicted_support_contact: bool | None
    overview: NotRequired[_Overview]
    health: float | None
    hunger: float | None


class _Equipped(TypedDict):
    submitted: bool
    slot: int


class _Closed(TypedDict):
    closed: bool


class _Watch(TypedDict):
    watching: list[int]
    layer: int


class _Use(TypedDict):
    submitted_tick: int
    against: list[int]


class _Start(TypedDict):
    started: bool
    requested_frames: int


class _Walk(TypedDict, total=False):
    state: str
    action: str
    target: tuple[int, int, int]
    status: str | None
    reason: str | None
    motion_outcome: str | None
    mining_release_unconfirmed: bool | None
    input_release_unconfirmed: bool | None
    submitted_frames: int | None
    expanded: int | None
    stand_position: tuple[int, int, int] | None
    matches: list[dict[str, Any]]
    edit_receipts: list[dict[str, Any]] | None
    server_position: tuple[float, float, float] | None
    feet_position: tuple[float, float, float] | None
    position_sequence: int | None
    position_source: str | None


class _Armor(TypedDict):
    submitted: bool
    requested_hidden: bool
    invisible_armor_enabled: bool | None
    observed_armor_hidden: bool | None


def _actor(bot: Client, actor) -> _Actor:
    target = bot.observed_navigation_target(actor.runtime_id)
    return {"entity_id": actor.entity_id,
            "navigation_feet": target.feet_position if target and target.entity.entity_id == actor.entity_id else None,
            "runtime_id": actor.runtime_id, "actor_type": actor.actor_type,
            "name": actor.name, "position": actor.position}


def _items(bot: Client, *, occupied_only=False) -> list[_Item]:
    registry = bot.item_registry
    return [
        {"slot": slot, "item_id": int(item.id), "count": int(item.stack_size),
         "name": registry.name_for_id(int(item.id)) if registry else None}
        for slot, item in sorted(bot.inventory_slots.items())
        if not occupied_only or item.id != 0
    ]


def _walk_pose(bot: Client) -> _Walk:
    motion = bot.movement_state
    report = motion.position_observation
    return {"feet_position": motion.feet_position, "server_position": report.position if report else None,
            "position_sequence": report.sequence if report else None, "position_source": report.source if report else None}


class PlayerActions:
    async def get_player_state(self, overview: StrictBool = False) -> _Player:
        """Read predicted feet_position and the last server protocol position.

        Set overview=true for occupied inventory slots, nearest actor and cached
        level/uphill exits. Missing observations are unknown. Sends no packets.
        """
        bot = self.connected_bot()
        motion = bot.movement_state
        report = motion.position_observation
        feet = motion.feet_position
        result: _Player = {
            "player_id": bot.player_id, "feet_position": feet, "moving": motion.moving,
            "position": report.position if report else None,
            "position_sequence": report.sequence if report else None,
            "position_source": report.source if report else None,
            "server_on_ground": motion.on_ground, "predicted_support_contact": motion.predicted_support_contact,
            "health": bot.health, "hunger": bot.hunger,
        }
        if overview:
            actor = bot.nearest_entity()
            cell = tuple(map(math.floor, feet)) if feet and all(map(math.isfinite, feet)) else None
            result["overview"] = {
                "items": _items(bot, occupied_only=True), "observed_slots": len(bot.inventory_slots),
                "nearest_entity": _actor(bot, actor) if actor else None,
                "feet_cell": cell, "dry_exits": bot.observed_dry_exits(cell) if cell else None,
            }
        return result

    async def get_inventory(self) -> _Inventory:
        """Read observed slots including empty slots. Missing slots are unknown."""
        return {"slots": _items(self.connected_bot())}

    async def get_entities(self, limit: int = 32, actor_type: str | None = None) -> _Actors:
        """List actors in snapshot order. Use entity_id for entity goals and runtime_id for interactions.

        An exact actor_type (e.g. minecraft:sheep) filters before limit. Total counts observed matches.
        Null navigation_feet means the SDK lacks a verified navigation target.
        """
        if limit < 1:
            raise ValueError("limit must be positive")
        bot = self.connected_bot()
        actors = bot.observed_entities
        if actor_type is not None:
            actors = tuple(actor for actor in actors if actor.actor_type == actor_type)
        return {"entities": [_actor(bot, a) for a in actors[:limit]], "total": len(actors)}

    async def find_blocks(self, name: str, radius: int = 16, limit: int = 16) -> _Search:
        """Search cached terrain around predicted feet by block name. Check complete before inferring absence."""
        return asdict(self.connected_bot().find_blocks(name, radius=radius, limit=limit))

    async def navigate_to(self, x: StrictInt, y: StrictInt, z: StrictInt, ticks: StrictInt = 160,
                          timeout: float = 15, allow_dig: StrictBool = False,
                          allow_place: StrictBool = False, edit_heuristic_weight: _SearchWeight = 1.0,
                          detour_heuristic_weight: _SearchWeight = 3.0,
                          edit_policy: EditPolicy = "avoid") -> _InteractionStart:
        """Start navigation to a feet cell. Poll get_walk_status for arrival and release evidence."""
        bot = self.connected_bot()
        self._check_movement_slot()
        goal = FootGoal((x, y, z))
        task = asyncio.create_task(goto(bot, x, y, z, timeout=timeout, ticks=ticks,
                                        allow_dig=allow_dig, allow_place=allow_place,
                                        edit_heuristic_weight=edit_heuristic_weight,
                                        detour_heuristic_weight=detour_heuristic_weight,
                                        edit_policy=edit_policy))
        self._movement = _MovementAction(bot, task, goal)
        return {"started": True, "action": "navigate_to", "target": goal.position, "requested_frames": ticks}

    async def mine_block(self, x: StrictInt, y: StrictInt, z: StrictInt,
                         face: StrictInt = 1, timeout: float = 15) -> _Update:
        """Mine a reachable block and wait for a matching update. Pickup is separate."""
        self._check_movement_slot()
        with self._connection_action() as bot:
            return asdict(await bot.mine_block((x, y, z), face=face, timeout=timeout))

    async def equip_item(self, slot: StrictInt | None = None, item_id: StrictInt | None = None) -> _Equipped:
        """Choose a hotbar slot or an observed item ID. Submission does not confirm server acceptance."""
        if (slot is None) == (item_id is None):
            raise ValueError("supply exactly one of slot or item_id")
        with self._connection_action() as bot:
            if item_id is not None:
                previous = bot.held_item.slot
                selected = await bot.select_hotbar_item(item_id)
                if selected is None:
                    raise ValueError("no available hotbar stack matches item_id")
                return {"submitted": selected.slot != previous, "slot": selected.slot}
            await bot.select_hotbar(slot)
        return {"submitted": True, "slot": slot}

    async def open_container(self, x: StrictInt, y: StrictInt, z: StrictInt,
                             face: StrictInt = 1, timeout: float = 15) -> _Window:
        """Open a reachable container and wait for the server window."""
        self._check_movement_slot()
        with self._connection_action() as bot:
            return asdict(await bot.open_container((x, y, z), face=face, timeout=timeout))

    async def close_container(self, timeout: float = 15) -> _Closed:
        """Close the currently active container and report whether a close was observed."""
        with self._connection_action() as bot:
            return {"closed": await bot.close_container(timeout=timeout) is not None}

    async def set_armor_hidden(self, hidden: bool) -> _Armor:
        """Submit an armor visibility preference on protocol 2259; acceptance is not confirmed."""
        with self._connection_action() as bot:
            await bot.set_armor_hidden(hidden)
            return {"submitted": True, "requested_hidden": hidden,
                    "invisible_armor_enabled": bot.invisible_armor_enabled,
                    "observed_armor_hidden": bot.armor_hidden}

    async def watch_block_update(self, x: int, y: int, z: int, layer: int = 0, timeout: float = 15) -> _Watch:
        """Arm a server UpdateBlock watcher before causing a world change."""
        bot = self.connected_bot()
        position = (x, y, z)
        key = (position, layer)
        previous = self._pending.get(key)
        if previous is not None:
            # Preserve unread updates, but allow retry once a watcher has failed.
            if not previous.done() or (not previous.cancelled() and previous.exception() is None):
                raise RuntimeError("this block is already being watched; read its update first")
        task = asyncio.create_task(bot.wait_for_block_update(position, layer=layer, timeout=timeout))
        self._pending[key] = task
        # The SDK subscribes before the server may publish an UpdateBlock.
        await asyncio.sleep(0)
        return {"watching": list(position), "layer": layer}

    async def wait_for_block_update(self, x: int, y: int, z: int, layer: int = 0) -> _Update:
        """Read a new server update from a previously armed watcher."""
        self.connected_bot()
        key = ((x, y, z), layer)
        task = self._pending.pop(key, None)
        if task is None:
            raise RuntimeError("watch_block_update must be called before wait_for_block_update")
        reader = asyncio.current_task()
        self._reading.add(reader)
        try:
            update = await task
            self._observed[key] = update
            return {"position": list(update.position), "runtime_id": update.runtime_id, "layer": update.layer}
        finally:
            self._reading.discard(reader)

    async def place_against(self, x: int, y: int, z: int, face: int = 1, slot: int = 0) -> _Use:
        """Submit an item-use frame against a server-observed support; not placement acceptance."""
        with self._connection_action() as bot:
            against = self._observed.get(((x, y, z), 0))
            if against is None:
                raise RuntimeError("read a server update for the support block first")
            tick = await bot.place_against(against, face=face, slot=slot)
        return {"submitted_tick": tick, "against": list(against.position)}

    async def get_block(self, x: int, y: int, z: int, layer: int = 0) -> _BlockSnapshot:
        """Read the latest block snapshot in the current dimension without sending a packet."""
        position = (x, y, z)
        bot = self.connected_bot()
        return self._block_snapshot(bot, position, layer, bot.observed_block(position, layer=layer))

    async def observe_blocks(
        self, positions: list[tuple[StrictInt, StrictInt, StrictInt]], layer: StrictInt = 0, timeout: float = 15,
    ) -> list[_BlockSnapshot]:
        """Read cells in order, requesting missing sections. Unobserved cells remain unknown at timeout."""
        with self._connection_action() as bot:
            blocks = await bot.observe_blocks(positions, layer=layer, timeout=timeout)
            return [self._block_snapshot(bot, cell, layer, block)
                    for cell, block in zip(positions, blocks, strict=True)]

    @staticmethod
    def _block_snapshot(bot, position, layer, block):
        return {"name": bot.observed_block_name(position, layer=layer),
                "position": position, "layer": layer, "observed": block is not None,
                "runtime_id": None if block is None else block.runtime_id,
                "is_air": None if block is None else block.is_air}

    async def place_block(
        self, x: int, y: int, z: int, expected_runtime_id: int, face: int = 1,
        click_pos: tuple[float, float, float] | None = None, timeout: float = 15,
    ) -> _PlacementReport:
        """Use the selected survival item and report independent world and slot observations."""
        with self._connection_action() as bot:
            try:
                result = await bot.place_block((x, y, z), face=face, expected_runtime_id=expected_runtime_id,
                                               click_pos=click_pos, timeout=timeout)
            except asyncio.CancelledError as error:
                result = getattr(error, "placement_progress", None)
                if result is None:
                    raise
        change = result.inventory_change
        return {"dimension_id": result.dimension_id, "target": result.target, "slot": result.slot,
                "submitted": result.submitted, "reason": result.reason, "world_change": result.world_change,
                "inventory_change": None if change is None else {
                    "before": _stack_snapshot(change.before), "after": _stack_snapshot(change.after),
                }}

    async def start_walk(self, ticks: int = 160) -> _Start:
        """Start a bounded walk without blocking the MCP client."""
        bot = self.connected_bot()
        self._check_movement_slot()
        self._movement = _MovementAction(bot, asyncio.create_task(bot.walk_forward(ticks)))
        await asyncio.sleep(0)
        return {"started": True, "requested_frames": ticks}

    async def plan_block_interaction(
        self, x: int, y: int, z: int, max_distance: float = 5.0, search_radius: int = 8,
        vertical_radius: int = 4, max_expansions: int = 16384, *, rules: _NavigationOptions | None = None,
    ) -> _InteractionPlan:
        """Plan a standing position with a clear hit on the target using observed terrain.

        The optional rules object overrides SDK action defaults. Set all_actions to
        true to start with every SDK action permitted, then set any exceptions.
        Null dig or placement limits mean unlimited. Null dig_blocks means any
        diggable material, an empty array permits none, and null support_block
        selects material from inventory. Coordinate lists accept [x, y, z] for the
        starting dimension or {"dimension": ..., "pos": [x, y, z]} for a fixed one.
        Each pressure_passages entry contains a plate coordinate followed by its door.
        Excluded passages cannot be opened by the bot. Protected digs mark cells
        that cannot be mined during navigation.
        """
        goal = BlockInteractionGoal((x, y, z), max_distance)
        rules = _interaction_rules(search_radius, vertical_radius, max_expansions, rules)
        plan = self.connected_bot().plan_navigation(goal, rules=rules)
        cost = None if plan.cost is None else {"numerator": plan.cost.numerator,
                                               "denominator": plan.cost.denominator}
        return {"target": goal.position, "dimension_id": plan.dimension_id, "start": plan.start,
                "status": plan.status, "nodes": plan.nodes, "endpoint": plan.endpoint,
                "matches": plan.matches, "cost": cost, "expanded": plan.expanded}

    async def start_block_interaction(
        self, x: int, y: int, z: int, max_distance: float = 5.0, search_radius: int = 8,
        vertical_radius: int = 4, max_expansions: int = 16384, ticks: int = 160, timeout: float = 15, *,
        rules: _NavigationOptions | None = None,
    ) -> _InteractionStart:
        """Start bounded navigation to a block hit. Read its outcome with get_walk_status.

        The optional rules object has the same action permissions as plan_block_interaction.
        """
        bot = self.connected_bot()
        self._check_movement_slot()
        goal = BlockInteractionGoal((x, y, z), max_distance)
        rules = _interaction_rules(search_radius, vertical_radius, max_expansions, rules)
        task = asyncio.create_task(bot.navigate(goal, rules=rules, ticks=ticks, timeout=timeout))
        self._movement = _MovementAction(bot, task, goal)
        await asyncio.sleep(0)
        return {"started": True, "action": "block_interaction", "target": goal.position, "requested_frames": ticks}

    async def request_sub_chunk(self, x: int, y: int, z: int) -> _SectionRequest:
        """Request the section containing these world block coordinates."""
        position = (x, y, z)
        with self._connection_action() as bot:
            await bot.request_sub_chunk(position)
        return {"requested": True, "position": position}

    def _check_movement_slot(self) -> None:
        if self._movement is not None or self._lifecycle.locked():
            raise RuntimeError("observe or stop the previous walk first")

    def _current_movement(self) -> _MovementAction:
        self.connected_bot()
        if self._movement is None:
            raise RuntimeError("start a walk or navigation first")
        return self._movement

    @staticmethod
    def _movement_outcome(action: _MovementAction, stopped: bool | None = None) -> dict:
        pose = _walk_pose(action.owner)
        if action.goal is None:
            if action.task.cancelled() and stopped is not None:
                return {"state": "cancelled", "submitted_frames": None, **pose}
            return {"state": "stopped" if stopped else "finished", "submitted_frames": action.task.result(),
                    **pose}
        try:
            result = action.task.result()
        except asyncio.CancelledError as error:
            result = None
            receipts = getattr(error, "navigation_edit_receipts", None)
        else:
            receipts = result.edit_receipts
        state = "cancelled" if result is None else "stopped" if result.status == "stopped" else "finished"
        return {"state": state, "action": action.kind, "target": action.goal.position,
                "status": None if result is None else result.status,
                "reason": None if result is None else result.reason,
                "motion_outcome": None if result is None else result.motion_outcome,
                "mining_release_unconfirmed": None if result is None else result.mining_release_unconfirmed,
                "input_release_unconfirmed": None if result is None else result.input_release_unconfirmed,
                "submitted_frames": None if result is None else result.frames,
                "expanded": None if result is None else result.expanded,
                "stand_position": None if result is None else result.stand_position,
                "matches": [] if result is None else [asdict(match) for match in result.matches],
                "edit_receipts": None if receipts is None else [asdict(receipt) for receipt in receipts],
                **pose}

    async def get_walk_status(
        self, wait_seconds: Annotated[float, Field(strict=True, ge=0, le=30)] = 0,
    ) -> _Walk:
        """Wait up to 30 seconds or poll immediately. A terminal read frees the movement slot.

        Check motion_outcome for arrival. A hold requires reconciliation before continuing.
        feet_position is predicted. server_position is the last protocol report.
        """
        action = self._current_movement()
        if wait_seconds and not action.task.done():
            await asyncio.wait((action.task,), timeout=wait_seconds)
            if self._current_movement() is not action:
                raise RuntimeError("movement changed while waiting")
        stopping = self._lifecycle.locked()
        if not action.task.done() or stopping:
            result = {"state": "running", **_walk_pose(action.owner)}
            if action.goal is not None:
                result.update(state="stopping" if stopping else "running", action=action.kind,
                              target=action.goal.position)
            return result
        self._movement = None
        return self._movement_outcome(action)

    async def stop_walk(self) -> _Walk:
        """Stop a running walk and wait for release of the movement input."""
        action = self._current_movement()
        if self._lifecycle.locked():
            raise RuntimeError("movement is already stopping")
        async with self._lifecycle:
            return await self._stop_movement(action)

    async def _stop_movement(self, action: _MovementAction) -> dict:
        if self._movement is not action or self.bot is not action.owner:
            raise RuntimeError("movement changed before it could be stopped")
        task = action.task
        was_running = not task.done()
        if was_running:
            await action.owner.stop_moving()
            if not task.done():
                task.cancel()
                await asyncio.wait((task,))
        self._movement = None
        return self._movement_outcome(action, stopped=was_running)

    async def _cancel_block_watchers(self) -> None:
        tasks = [*self._pending.values(), *self._reading]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._reading.clear()
        self._observed.clear()

    async def _cancel_movement(self, action: _MovementAction) -> None:
        action.task.cancel()
        await asyncio.gather(action.task, return_exceptions=True)
        self._movement = None
