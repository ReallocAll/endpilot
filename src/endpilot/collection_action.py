"""A single target, from admission through the last owned pickup frame."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
import math
from time import monotonic

from ._drop_attempt import _DropAttempt, PickupRouteObservation
from ._navigation_attempt import NavigationBudget, NavigationRouteView
from .block_raycast import _target_face_probe
from .blocks import MiningAborted, MiningFaceUnavailable
from .collection_receipts import BlockCollection, _CollectionObservation, _KELP
from .collection_storage import CollectionStorage, CollectionStorageResult, _registered_storage_items, _store_for_collection
from .entity_state import EntityState
from .harvest import HarvestToolAcquisition, HarvestToolChest
from .inventory import _InventoryMoveNotSubmitted, _MAIN_INVENTORY_SIZE, _stack_snapshot
from .item_registry import vanilla_item_stack_limits
from .movement import BlockApproach
from .navigation import AllGoal, BlockFaceGoal, BlockInteractionGoal, BlockInteractionMatch, FootGoal, NavigationRules, _collection_rules
from .protocol import _supports_feature


@dataclass(frozen=True, slots=True)
class _CollectionCutoffs:
    """Absolute phase boundaries. Only the pickup wait uses the event loop clock."""
    target: float | None = None
    pickup: float | None = None
    mining: float | None = None
    follow_start: float | None = None
    follow_end: float | None = None

    @classmethod
    def from_timeouts(cls, work, target, pickup, mining, follow):
        def deadline(name, value, clock=monotonic):
            if value is None:
                return None
            if isinstance(value, bool) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name}_timeout must be finite and nonnegative")
            return clock() + value

        end = deadline("work", work)
        loop = asyncio.get_running_loop()
        if end is not None:
            if any(v is not None for v in (target, pickup, mining, follow)):
                raise ValueError("work_timeout cannot be combined with individual phase cutoffs")
            return cls(end, loop.time() + max(0., end - monotonic()), end, follow_end=end)
        return cls(deadline("target_start", target), deadline("pickup_wait", pickup, loop.time),
                   deadline("break_start", mining), deadline("drop_follow_start", follow))

    def target_expired(self):
        return self.target is not None and monotonic() >= self.target

    def mining_expired(self):
        return self.mining is not None and monotonic() >= self.mining


@dataclass(frozen=True, slots=True)
class _CollectionSupply:
    """Tools and storage authorized once for the entire batch."""
    chests: tuple[HarvestToolChest, ...] = ()
    ordered: bool = False
    storage: CollectionStorage | None = None
    items: dict[int, str] | None = None

    @classmethod
    def authorize(cls, bot, chest, chests, storage, timeout):
        if chest is not None and not isinstance(chest, HarvestToolChest):
            raise TypeError("tool_chest must be a HarvestToolChest")
        ordered = chests is not None
        if ordered:
            if chest is not None:
                raise ValueError("tool_chest and tool_chests are mutually exclusive")
            if not isinstance(chests, Sequence) or isinstance(chests, (str, bytes, bytearray)):
                raise TypeError("tool_chests must be a sequence of HarvestToolChest")
            selected = tuple(chests)
            if any(not isinstance(entry, HarvestToolChest) for entry in selected):
                raise TypeError("tool_chests must contain only HarvestToolChest entries")
        else:
            selected = () if chest is None else (chest,)
        if storage is None:
            return cls(selected, ordered)
        if not isinstance(storage, CollectionStorage):
            raise TypeError("storage must be a CollectionStorage")
        if timeout is None or not 0 < timeout < math.inf:
            raise ValueError("collection timeout must be finite and positive when storage is enabled")
        return cls(selected, ordered, storage, _registered_storage_items(bot.item_registry, storage.item))


def _settled_refill_miss(acquisition: HarvestToolAcquisition | None) -> bool:
    if acquisition is None or acquisition.transfer is not None:
        return False
    # A collection refill opens its own window. Harvest preserves this status
    # only after the owned window's matching close completes normally.
    return ((acquisition.status == "tool_unavailable" and acquisition.window is not None)
            or (acquisition.status == "chest_approach_unreachable" and acquisition.window is None))


class _BeforeStartRejected(Exception):
    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


@dataclass(frozen=True, slots=True)
class _ParkedDrop:
    rules: NavigationRules
    visited: frozenset[tuple[int, int, int]]

    def relocated(self, actors, current):
        point, grounded = actors.item_footing(current)
        return grounded is True and point is not None and tuple(map(math.floor, point)) not in self.visited

    @classmethod
    def after(cls, current, previous, routes, attempt, rules, radius):
        if not routes or attempt.budget is None:
            return None
        route = routes[-1].result
        refused_edge = route.status == "unknown" and route.reason == "edge_unavailable"
        if route.release_failure or not (route.arrived or refused_edge):
            return None
        rules = _collection_rules(rules, radius)
        left = rules.max_expansions - attempt.budget.expanded
        if left <= 0:
            return None
        if not all(map(math.isfinite, current.position)):
            return None
        visited = previous.visited if previous else frozenset()
        cell = tuple(map(math.floor, current.position))
        return cls(replace(rules, max_expansions=left), visited | {cell})


class _BlockAttempt:
    """Hold the original selection across queueing, equipment changes and transport."""

    def __init__(self, session, position, before, dimension, epoch, *, timeout, ticks=0, search_radius=0,
                 progress=None, supply=_CollectionSupply(), bot=None, requested_drop_id=None,
                 cutoffs=_CollectionCutoffs(), fixed=None, prefer_current=False, route_guard=None,
                 pickup_wait_timeout=None, rules=None):
        self.session = session
        self.blocks = session.blocks
        self.movement = session.movement
        self.harvest = session.harvest
        self.dimension = dimension
        self.epoch = epoch
        self.evidence = BlockCollection(position, "interrupted", before, mining_start_submitted=False)
        self.progress = progress
        self.bot = bot
        self.supply = supply
        self.requested_drop_id = requested_drop_id
        self.timeout = timeout
        self.ticks = ticks
        self.rules = rules
        self.search_radius = search_radius if rules is None else rules.search_radius
        self.cutoffs = cutoffs
        self.pickup_wait_timeout = pickup_wait_timeout
        self.fixed = fixed
        self.prefer_current = prefer_current
        self.route_guard = route_guard
        self.refused = False
        self.stance = None

    def remaining(self):
        if self.progress is None:
            return max(0., self.cutoffs.mining - monotonic())
        return self.timeout

    def allowed(self, route=NavigationRouteView()):
        if not self.refused and self.route_guard is not None:
            self.refused = self.route_guard(route) is not True
        return not self.refused

    def remember(self, **changes):
        self.evidence = replace(self.evidence, **changes)
        if self.progress is not None:
            self.progress.active = self.evidence

    def not_started(self, status):
        return replace(self.evidence, status=status,
                       timed_out=status in ("break_start_timeout", "budget_exhausted", "tool_timeout"),
                       input_release_unconfirmed=self.evidence.input_release_unconfirmed
                       or self.movement._motion.unconfirmed_ground_release_tick is not None,
                       mining_release_unconfirmed=self.evidence.mining_release_unconfirmed
                       or self.blocks.mining.release_unconfirmed)

    def check_target(self, *, check_observation=True):
        self.session._check_connection()
        if self.blocks.dimension_id != self.dimension:
            return "dimension_changed"
        self.blocks.require_life(self.epoch)
        if check_observation and self.blocks.observed_block(self.evidence.position) != self.evidence.block_before:
            return "target_changed"

    def require_target(self):
        if not self.allowed():
            raise _BeforeStartRejected("stopped")
        if self.cutoffs.mining_expired():
            raise _BeforeStartRejected("break_start_timeout")
        if status := self.check_target():
            raise _BeforeStartRejected(status)
        if self.blocks.mining.release_unconfirmed:
            raise _BeforeStartRejected("mining_release_unconfirmed")
        if self.blocks.mining.input_held:
            raise _BeforeStartRejected("mining_input_busy")

    async def run(self):
        before = self.evidence.block_before
        if before is None or before.is_air is None:
            return self.not_started("target_unobserved")
        if before.is_air:
            return self.not_started("target_air")
        if status := self.check_target():
            return self.not_started(status)
        self.remember()
        try:
            self.require_target()
            storage = self.supply.storage
            if storage and storage.before_dig_when_full and not await self._store_before_dig():
                return self.not_started("storage_unconfirmed")
            await self._equip()
            result = await self._mine()
        except _BeforeStartRejected as error:
            return self.not_started(error.status)
        self.session._check_connection()
        return result

    def _remember_storage(self, chest, attempt, *, new_visit):
        attempts = self.evidence.storage_attempts
        if chest is None and attempts:
            chest, previous = attempts[-1]
            attempt = replace(attempt, transfer=previous.transfer)
        if chest is not None:
            entry = (chest, attempt)
            attempts = (*attempts, entry) if new_visit else (*attempts[:-1], entry)
        self.remember(storage_attempt=attempt, storage_attempts=attempts)

    async def _equip(self):
        progress = self.progress
        settle = progress is not None and progress.settle
        chests = self.supply.chests
        while True:
            self.match = await self._select_face(settle)
            self.require_target()
            remaining = self.remaining()
            try:
                async with asyncio.timeout(remaining if progress is None else None):
                    tool = await self.harvest.equip(
                        self.evidence.position, timeout=remaining, requested_drop_id=self.requested_drop_id,
                    )
            except TimeoutError:
                self.session._check_connection()
                raise _BeforeStartRejected("tool_timeout") from None
            self.remember(tool=tool)
            if status := self.check_target():
                raise _BeforeStartRejected(status)
            if tool is not None:
                self.equipped = self.harvest._equipped_stack(tool) if self.stance else None
                return
            if not chests:
                raise _BeforeStartRejected("tool_unavailable")
            await self._refill(chests)
            chests = ()
            settle = False

    async def _refill(self, chests):
        def record(acquisition):
            attempts = self.evidence.tool_refill_attempts
            if self.supply.ordered:
                attempts += ((chest, acquisition),)
            self.remember(tool_acquisition=acquisition, tool_refill_attempts=attempts)

        for chest in chests:
            try:
                acquisition = await self._refill_tool(chest)
            except (Exception, asyncio.CancelledError) as error:
                record(getattr(error, "harvest_progress", None))
                if not isinstance(error, TimeoutError):
                    raise
                self.session._check_connection()
                raise _BeforeStartRejected("tool_timeout") from None
            record(acquisition)
            status = self.check_target()
            miss = self.supply.ordered and _settled_refill_miss(acquisition)
            equipped = acquisition is not None and acquisition.status == "equipped"
            if status == "dimension_changed":
                raise _BeforeStartRejected(status)
            if self.supply.ordered and (miss or equipped) and self.harvest._window_busy() is not None:
                raise _BeforeStartRejected("tool_refill_failed")
            if status:
                raise _BeforeStartRejected(status)
            if not miss:
                break
        if acquisition is None or acquisition.status == "tool_unavailable":
            raise _BeforeStartRejected("tool_unavailable")
        if not equipped:
            raise _BeforeStartRejected("tool_refill_failed")

    async def _select_face(self, settle):
        position = self.evidence.position
        if self.fixed is not None:
            stand, face = self.fixed
            x, y, z = stand
            if position in ((x, y - 1, z), stand, (x, y + 1, z)):
                raise _BeforeStartRejected("target_supports_stance")
            self.stance = stand, self._mining_stance(stand)
            eye, _ = self.movement.raycast_pose
            status, match = _target_face_probe(
                position, dimension_id=self.dimension, max_distance=self.blocks.ordinary_mining_selection_range,
                outline_at=self.blocks._outline_at, prove_known_screen=True, required_face=face,
            )(eye)
            if match is None:
                raise _BeforeStartRejected("unobserved" if status == "unknown" else "unreachable")
            return match
        if self.prefer_current and (current := self._current_approach(position)) is not None:
            approach, match, stamp = current
            self.stance = approach.stand_position, stamp
            self.remember(approach=approach)
            return match
        visible = BlockInteractionGoal(position, max_distance=self.blocks.ordinary_mining_selection_range)
        timeout = self.remaining()
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        route = await self.movement._navigate_goal(
            self.blocks, visible, self._navigation_rules(), NavigationBudget(allowance=self.ticks, deadline=deadline),
            preferred_goal=AllGoal((BlockFaceGoal(position), visible)), settle_epoch=self.epoch if settle else None,
            route_guard=self.allowed if self.route_guard is not None else None,
        )
        match = next((face for face in route.matches if isinstance(face, BlockInteractionMatch)), None)
        approach = BlockApproach.from_route(route, match.face if match else None)
        self.remember(approach=approach, input_release_unconfirmed=route.input_release_unconfirmed,
                      mining_release_unconfirmed=route.mining_release_unconfirmed)
        if route.release_failure:
            raise _BeforeStartRejected(route.release_failure)
        # Replacement can make a counted candidate unreachable mid-route.
        recheck = route.arrived
        if self.progress is not None:
            recheck |= not self.progress.refresh and self.evidence.tool_acquisition is not None
            recheck |= self.progress.item_id is not None and approach.status in ("unreachable", "unobserved")
        if status := self.check_target(check_observation=recheck):
            raise _BeforeStartRejected(status)
        if not route.arrived:
            raise _BeforeStartRejected(approach.status)
        if match is None or match.position != position:
            raise _BeforeStartRejected("unobserved")
        return match

    def _navigation_rules(self):
        if not (0 <= self.ticks < math.inf and 0 <= self.search_radius < math.inf):
            raise ValueError("ticks and search radii must be finite and nonnegative")
        return _collection_rules(self.rules, self.search_radius)

    def _admit_start(self):
        self.require_target()
        progress = self.progress
        if progress is not None and progress.remaining_count is not None:
            balanced, _ = progress.reconcile()
            if not balanced:
                raise _BeforeStartRejected("inventory_unconfirmed")
            if progress.remaining_count <= 0:
                raise _BeforeStartRejected("stopped")
        tool = self.evidence.tool
        if self.stance:
            stand, stamp = self.stance
            pose = self._mining_stance(stand, input_owned=True, strict=self.fixed is None)
            if (pose if self.fixed else self.movement._stop_pose_stamp()) != stamp:
                raise _BeforeStartRejected("stance_changed")
            if self.equipped is None or self.harvest._equipped_stack(tool) != self.equipped:
                raise _BeforeStartRejected("tool_unavailable")
        if self.requested_drop_id is not None and not self.harvest._has_equipped_drop_tool(
                self.evidence.block_before, tool, self.requested_drop_id):
            raise _BeforeStartRejected("tool_unavailable")
        storage = self.supply.storage
        if storage and storage.before_dig_when_full:
            slots = self.blocks.inventory.slots
            if (not self._preflight_inventory_is_observed(slots)
                    or all(slots[index].id for index in range(_MAIN_INVENTORY_SIZE))
                    or (self.evidence.storage_attempt is not None and self.harvest._window_busy() is not None)):
                raise _BeforeStartRejected("storage_unconfirmed")

    def _prepare_start(self):
        self._admit_start()
        match = self.match
        try:
            self.blocks._aim_mining_face(match.position, match.face, match.click_pos, encoded=self.stance is not None)
        except MiningFaceUnavailable as error:
            raise _BeforeStartRejected("unobserved" if error.status == "unknown" else "unreachable") from None
        self.prepared = self.movement.raycast_pose

    def _mining_stance(self, stand, *, input_owned=False, strict=False):
        pose = self.movement._mining_stance(self.blocks, stand, input_owned=input_owned, strict=strict)
        if pose is None:
            raise _BeforeStartRejected("stance_unconfirmed")
        if self.movement._foot_cell(self.movement.input_position) != stand:
            raise _BeforeStartRejected("stance_changed" if strict else "stance_unconfirmed")
        return pose

    def _validate_aim(self, prepared, position, face):
        eye, rotation = self.movement.raycast_pose
        if (eye, rotation) != prepared:
            raise _BeforeStartRejected("stance_changed")
        aim = self.blocks.packets.protocol.binding.Vec2(x=rotation[0], y=rotation[1])
        hit = self.blocks._encoded_mining_ray(eye, aim)
        if hit.position != position or hit.face != face:
            raise _BeforeStartRejected("unobserved" if hit.status == "unknown" else "unreachable")

    def _current_approach(self, position):
        movement, blocks = self.movement, self.blocks
        origin = movement._stationary_mining_pose()
        if origin is None or blocks.mining.input_held:
            return None
        x, y, z = stand = movement._foot_cell(origin[0])
        if position in ((x, y - 1, z), stand, (x, y + 1, z)):
            raise _BeforeStartRejected("target_supports_stance")
        try:
            self._mining_stance(stand, strict=True)
        except _BeforeStartRejected:
            return None
        hit = blocks._sample_mining_face(position, encoded=True)
        if (hit.status != "hit" or hit.position != position or hit.face is None or hit.click_pos is None
                or hit.distance is None or not 0 <= hit.distance <= blocks.ordinary_mining_selection_range):
            return None
        match = BlockInteractionMatch(position, hit.face, hit.click_pos)
        return BlockApproach("reached", 0, stand, hit.face, source="current_stance"), match, movement._stop_pose_stamp()

    async def _refill_tool(self, chest):
        target = self.evidence.block_before
        chest_block = self.harvest._refill_chest(target, chest.position, requested_drop_id=self.requested_drop_id)
        if chest_block is None:
            return None
        if (busy := self.harvest._window_busy()) is not None:
            return HarvestToolAcquisition(busy)
        goal = BlockInteractionGoal(chest.position, max_distance=self.blocks.ordinary_chest_selection_range, use_block=True)
        async with asyncio.timeout(self.timeout):
            route = await self.movement._navigate_goal(
                self.blocks, goal, self._navigation_rules(), NavigationBudget(allowance=self.ticks, deadline=None),
            )
        self.session._check_connection()
        if self.blocks.dimension_id != self.dimension:
            return None
        self.blocks.require_life(self.epoch)
        status = BlockApproach.from_route(route, None).status
        if self.progress.refresh and route.status not in ("reached", "unreachable"):
            return HarvestToolAcquisition(f"chest_approach_{status}")
        if self.blocks.observed_block(target.position) != target:
            return None
        if (busy := self.harvest._window_busy()) is not None:
            return HarvestToolAcquisition(busy)
        if not route.arrived:
            if (self.supply.ordered and route.status == "unreachable"
                    and self.harvest._refill_chest(
                        target, chest.position, requested_drop_id=self.requested_drop_id,
                    ) != chest_block):
                return None
            return HarvestToolAcquisition(f"chest_approach_{status}")
        match, = route.matches
        assert isinstance(match, BlockInteractionMatch) and match.position == chest.position
        session = None

        def track_owned_window(owned):
            nonlocal session
            session = self.harvest._containers._session_for(owned)

        acquisition = await self.harvest._equip_from_chest(
            self.bot, target.position, chest=chest.position, chest_slots=chest.chest_slots,
            inventory_slots=chest.inventory_slots, face=match.face, click_pos=match.click_pos, timeout=self.timeout,
            expected_target=target, expected_chest=chest_block, expected_epoch=self.epoch,
            on_owned_window=track_owned_window if self.supply.ordered else None,
            requested_drop_id=self.requested_drop_id,
        )
        if (session is not None and session.ended.is_set() and not session.acknowledged
                and acquisition.status in ("equipped", "tool_unavailable")):
            return replace(acquisition, status="window_changed")
        return acquisition

    def _pickup_is_blocked(self, slots, drop: EntityState, *, submitting: int | None = None) -> bool:
        if not self.harvest._inventory_is_observed(slots, submitting=submitting):
            return False
        main = (slots[index] for index in range(_MAIN_INVENTORY_SIZE))
        matching = []
        for stack in main:
            if not stack.id:
                return False
            if stack.id == drop.item_network_id:
                matching.append(stack)
        if not matching:
            return True
        protocol = self.blocks.packets.protocol.number
        limit = (vanilla_item_stack_limits(protocol).get(drop.item_id)
                 if _supports_feature(protocol, "ordinary_survival_actions") else None)
        return limit is not None and all(stack.stack_size == limit for stack in matching)

    def _preflight_inventory_is_observed(self, slots, *, submitting: int | None = None) -> bool:
        return (not self.blocks.inventory._main_inventory_has_count_gaps()
                and self.harvest._inventory_is_observed(slots, submitting=submitting))

    async def _store_before_dig(self):
        storage, items = self.supply.storage, self.supply.items
        inventory = self.blocks.inventory
        slots = inventory.slots
        if not self._preflight_inventory_is_observed(slots):
            self._remember_storage(None, CollectionStorageResult("unobserved"), new_visit=False)
            return False
        if any(not slots[index].id for index in range(_MAIN_INVENTORY_SIZE)):
            return True

        expected = {index: _stack_snapshot(slots[index]) for index in storage.inventory_slots}
        sources = [index for index, stack in expected.items() if stack.item_id in items]
        if not sources:
            self._remember_storage(None, CollectionStorageResult("source_exhausted"), new_visit=False)
            return False

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        cleared = set()

        for source_slot in sources:
            time_left = deadline - loop.time()
            if time_left <= 0:
                self._remember_storage(None, CollectionStorageResult("timeout"), new_visit=False)
                raise TimeoutError("preflight storage timed out")
            before = expected[source_slot]
            started = False
            last_chest = last_attempt = None

            def authorize(request_id):
                nonlocal started
                if (status := self.check_target()) is not None:
                    raise _InventoryMoveNotSubmitted(status)
                current = inventory.slots
                if not self._preflight_inventory_is_observed(current, submitting=request_id):
                    raise _InventoryMoveNotSubmitted("unobserved")
                for index, stack in expected.items():
                    if index in cleared:
                        if current[index].id:
                            raise _InventoryMoveNotSubmitted("source_changed")
                    elif (not started or index != source_slot) and _stack_snapshot(current[index]) != stack:
                        raise _InventoryMoveNotSubmitted("source_changed")
                if request_id is not None:
                    started = True

            def remember(chest, attempt):
                nonlocal last_chest, last_attempt
                self._remember_storage(chest, attempt, new_visit=chest is not None and chest != last_chest)
                last_chest = chest
                last_attempt = attempt

            try:
                authorize(None)
                attempt = await _store_for_collection(
                    self.bot, storage, items=items, item_id=before.item_id,
                    source_slot=source_slot, count=before.count, dimension_id=self.dimension, epoch=self.epoch,
                    ticks=self.ticks, search_radius=self.search_radius, timeout=time_left, authorize=authorize, record=remember,
                    whole_source=True,
                )
                if attempt.stop_reason != "complete":
                    return False
                if attempt.transfer is None or attempt.transfer.confirmed_count != before.count:
                    remember(last_chest, replace(attempt, stop_reason="unconfirmed"))
                    return False
                cleared.add(source_slot)
                authorize(None)
            except _InventoryMoveNotSubmitted as stopped:
                if last_attempt is None:
                    remember(None, CollectionStorageResult(str(stopped)))
                else:
                    remember(last_chest, replace(last_attempt, stop_reason=str(stopped)))
                return False
        return True

    async def _store_for_drop(self, observation, timeout):
        storage, items = self.supply.storage, self.supply.items
        candidates = observation.pickup_candidates()
        if len(candidates) != 1:
            return
        drop, = candidates
        if observation.live_drop(drop) is None:
            return
        inventory = self.blocks.inventory
        slots = inventory.slots
        if not self._pickup_is_blocked(slots, drop):
            return

        last_chest = None

        def remember(chest: tuple[int, int, int] | None, attempt: CollectionStorageResult) -> None:
            nonlocal last_chest
            last_chest = chest
            observation.record_storage(chest, attempt)
            self._publish(observation.result())

        source_slot = next((slot for slot in storage.inventory_slots if slots[slot].id in items), None)
        if source_slot is None:
            remember(None, CollectionStorageResult("source_exhausted"))
            return
        source = _stack_snapshot(slots[source_slot])
        observation.begin_storage(source.item_id)

        def authorize(request_id: int | None) -> None:
            self.session._check_connection()
            if self.blocks.dimension_id != self.dimension or self.blocks.life_epoch != observation.epoch:
                raise _InventoryMoveNotSubmitted("world_changed")
            if observation.live_drop(drop) is None:
                raise _InventoryMoveNotSubmitted("drop_changed")
            if not observation.storage_write_seen:
                current_slots = inventory.slots
                if _stack_snapshot(current_slots.get(source_slot)) != source:
                    raise _InventoryMoveNotSubmitted("source_changed")
                if not self._pickup_is_blocked(current_slots, drop, submitting=request_id):
                    raise _InventoryMoveNotSubmitted("inventory_available")
            # After the first write the storage helper checks its selected
            # slot against the last matching source receipt.
            if request_id is not None:
                observation.storage_write_seen = True

        try:
            attempt = await _store_for_collection(
                self.bot, storage, items=items, item_id=source.item_id, source_slot=source_slot, count=source.count,
                dimension_id=self.dimension, epoch=observation.epoch, ticks=self.ticks, search_radius=self.search_radius,
                timeout=timeout, authorize=authorize, record=remember,
            )
        except (Exception, asyncio.CancelledError) as error:
            if observation.storage_attempt is None:
                reason = ("cancelled" if isinstance(error, asyncio.CancelledError) else
                          "timeout" if isinstance(error, TimeoutError) else "error")
                remember(None, CollectionStorageResult(reason, getattr(error, "transfer_progress", None)))
            raise
        if attempt.stop_reason == "complete":
            transfer = attempt.transfer
            if transfer is None or transfer.stop_reason != "complete" or transfer.confirmed_count != source.count:
                attempt = replace(attempt, stop_reason="unconfirmed")
        if observation.storage_attempt != attempt:
            remember(last_chest, attempt)

    def _publish(self, result):
        if self.progress is not None:
            self.progress.active = self._finish(result)

    def _finish(self, result):
        release = self.blocks.mining.release_unconfirmed
        status = result.status
        if self.fixed:
            if release:
                status = "mining_release_unconfirmed"
            elif status == "collected" and result.timed_out:
                status = "timeout"
            elif status == "collected" and result.pickup_drop is None:
                status = "ambiguous_drop"
        return replace(result, status=status, mining_release_unconfirmed=release,
                       input_release_unconfirmed=self.movement._motion.unconfirmed_ground_release_tick is not None
                       or (result.drop_origin_route is not None and result.drop_origin_route.input_release_unconfirmed)
                       or any(r.result.input_release_unconfirmed for r in result.pickup_routes)
                       or result.input_release_unconfirmed)

    async def _wait_for_pickup_change(self, observation, until, *, landings=()) -> bool:
        """Race a receipt or a bound landing against the original guard and cutoff."""
        def moved(event):
            if event.on_ground and any(drop.same_actor(event.entity) for drop in landings):
                observation.changed.set()

        unsubscribe = None
        if landings:
            unsubscribe = self.session.entities.subscribe_entity_movement(moved)
        try:
            observation.changed.clear()
            loop = asyncio.get_running_loop()
            while self.allowed():
                remaining = None if until is None else until - loop.time()
                if remaining is not None and remaining <= 0:
                    return False
                wait = remaining
                if self.route_guard is not None:
                    wait = .15 if wait is None else min(.15, wait)
                cutoff = asyncio.timeout(wait)
                try:
                    async with cutoff:
                        await observation.changed.wait()
                except TimeoutError:
                    if not cutoff.expired():
                        raise
                else:
                    return True
            return False
        finally:
            if unsubscribe is not None:
                unsubscribe()

    def _pickup_allowance(self) -> int:
        """Share the block approach budget across all subsequent pickup movement."""
        approach = self.evidence.approach
        if self.fixed is not None or approach is None:
            return 0
        if approach.source == "current_stance":
            return int(self.ticks)
        # Moving frames omit neutral input and uncertain handoffs.
        route = approach.navigation_result
        if route is None or route.charged_ticks is None:
            return 0
        return max(0, int(self.ticks) - route.charged_ticks)

    async def _approach_drop_origin(self, observation, ticks, deadline):
        """Approach a group before its members scatter, using at most two dry edges."""
        target = self.evidence.position
        origin = self.movement._pickup_cell(self.blocks)
        if origin is None or abs(origin[1] - target[1]) > 1 or self.search_radius < 1:
            return
        x, y, z = target
        if abs(origin[0] - x) + abs(origin[2] - z) != 1:
            return

        def clear():
            return (observation.after is not None and observation.after.is_air is True
                    and self.blocks.observed_block(target) == observation.after
                    and self.blocks.terrain.flat_stance(target) is True
                    and self.blocks._dry_full_support((x, y - 1, z)) is True)

        def local_path(plan):
            # Descent can need a lateral landing before entering the target.
            if plan is None:
                return True
            return (1 <= len(plan.nodes) <= 3 and plan.nodes[-1] == target
                    and all(max(abs(a-x), abs(c-z)) <= 1 and min(y, origin[1]) <= b <= max(y, origin[1])
                            for a, b, c in plan.nodes))

        def guard(view):
            return (self.allowed(view) and clear() and local_path(view.plan)
                    and any(observation.live_drop(d) is not None for d in observation.pickup_candidates()))

        if not clear() or sum(observation.live_drop(d) is not None for d in observation.pickup_candidates()) < 2:
            return
        attempt = observation.follow = _DropAttempt()
        attempt.budget = NavigationBudget(allowance=ticks, deadline=deadline)
        rules = self._navigation_rules()
        rules = replace(rules, search_radius=1, max_expansions=min(16, rules.max_expansions),
                        allow_swimming=False, allow_sprinting=False, allow_parkour=False)
        observation.drop_origin_route = await self.movement._navigate_goal(
            self.blocks, FootGoal(target), rules, attempt.budget, route_guard=guard)
        return attempt

    def _direction_allowed(self, started: bool) -> bool:
        cutoffs = self.cutoffs
        return (self.allowed() and (started or cutoffs.follow_start is None or monotonic() < cutoffs.follow_start)
                and (cutoffs.follow_end is None or monotonic() < cutoffs.follow_end))

    async def _pursue_drop(self, observation, drop, current, previous, ticks, end):
        entities, blocks, cutoffs = self.session.entities, self.blocks, self.cutoffs
        attempt = observation.follow = _DropAttempt()

        def resolve(selected):
            return observation.live_drop(drop) if selected == current.runtime_id else None

        if cutoffs.follow_start is not None:
            # A start-only cutoff is checked at the first directed input.
            # It must not stop a follow already in progress.
            await blocks.movement.follow_entity(
                entities, current.runtime_id, ticks=ticks, stop_distance=0, _resolve=resolve,
                _pickup=attempt, _allowed=self._direction_allowed,
            )
            return
        # The shared work deadline caps route search and pursuit. Input
        # cleanup retains its normal ownership beyond the cutoff.
        rules = self.rules if previous is None else previous.rules
        start = len(observation.pickup_routes)
        if cutoffs.follow_end is not None:
            end = min(end, cutoffs.pickup)
        await blocks.movement._approach_drop(
            blocks, entities, current, resolve, ticks=ticks, deadline=end,
            rules=rules, search_radius=self.search_radius, route_guard=self.allowed if self.route_guard is not None else None,
            _pickup=attempt, on_route_result=lambda route, endpoint: observation.pickup_routes.append(
                PickupRouteObservation(current.runtime_id, current.entity_id, route, endpoint)),
        )
        return _ParkedDrop.after(current, previous, observation.pickup_routes[start:], attempt, rules, self.search_radius)

    async def _mine(self):
        blocks, entities = self.blocks, self.session.entities
        position, epoch = self.evidence.position, self.epoch
        progress = self.progress
        timeout = self.remaining()
        cutoffs = self.cutoffs
        packets = blocks.packets
        b = packets.protocol.binding
        kelp = False
        if not self.fixed and (progress is None or progress.allow_kelp) and blocks.hashed_runtime_ids:
            state = blocks.ordinary_block_state(position)
            kelp = state is not None and state.name == _KELP and state.properties == {"kelp_age": 0}
        observation = _CollectionObservation(
            blocks, entities, self.evidence, epoch, kelp=kelp,
            requested_drop_id=self.requested_drop_id if self.fixed else progress.item_id if progress else None,
            remaining_count=progress.remaining_count if progress else None,
            allow_other_item_at_timeout=self.fixed is None,
        )
        deadline = asyncio.timeout(timeout)
        allowed = self.allowed
        route_guard = self.route_guard

        def pickup_cutoff_result() -> BlockCollection:
            if not observation.batch_pending:
                result = observation.result()
                if result.status in ("collected", "ambiguous_drop", "taken_by_other"):
                    return result
            observation.settle(timed_out=not self.refused)
            result = observation.result(timed_out=not self.refused)
            if self.refused and result.status not in ("collected", "ambiguous_drop", "taken_by_other"):
                return replace(result, status="stopped")
            return result

        def confirm_start():
            self._admit_start()
            if self.stance:
                self._validate_aim(self.prepared, position, self.match.face)
            if progress is not None:
                observation.remaining_count = progress.remaining_count
            observation.start()

        def submitted():
            observation.start_submitted = True

        async def mine_and_wait():
            pickup_deadline = cutoffs.pickup
            blocks.require_life(epoch)
            try:
                await blocks.mining.mine_block(
                    position, face=self.match.face, timeout=timeout, before_start=confirm_start, _prepare_start=self._prepare_start,
                    _accept_update=observation.accept_kelp_update if kelp else None,
                    _start_submitted=submitted,
                    _continue_guard=allowed if route_guard is not None else None,
                )
            except MiningAborted:
                if not self.refused:
                    raise
                return pickup_cutoff_result()
            # Each actor keeps its own search allowance. A later grounded
            # move can reopen pursuit, never the original block transaction.
            followed = {}
            landing_until = None
            pickup_moved = False
            remaining_follow_ticks = self._pickup_allowance()
            while True:
                if observation.batch_pending:
                    if not await self._wait_for_pickup_change(observation, pickup_deadline):
                        return pickup_cutoff_result()
                    continue
                result = observation.result()
                if result.status in ("collected", "ambiguous_drop", "taken_by_other"):
                    return result
                if not allowed():
                    return pickup_cutoff_result()
                candidates = observation.pickup_candidates()
                if result.status == "inventory_unconfirmed":
                    pickup_deadline = cutoffs.pickup
                elif (self.pickup_wait_timeout is not None and pickup_deadline is None
                        and len(candidates) == 1 and observation.live_drop(candidates[0]) is not None):
                    pickup_deadline = asyncio.get_running_loop().time() + self.pickup_wait_timeout
                if (self.supply.storage is not None and observation.storage_attempt is None and len(candidates) == 1
                        and result.status == "pickup_unconfirmed"):
                    drop, = candidates
                    remaining = deadline.when() - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        observation.settle(timed_out=True)
                        return observation.result(timed_out=True)
                    await self._store_for_drop(observation, remaining)
                    attempt = observation.storage_attempt
                    if attempt is not None:
                        result = observation.result()
                        # A matching pickup removes the actor before its inventory update can arrive.
                        if (attempt.stop_reason != "complete" or result.pickup_confirmed
                                or (result.status != "inventory_unconfirmed" and observation.live_drop(drop) is None)):
                            return result
                        followed.pop(drop._drop_key, None)
                landings = []
                if result.status == "pickup_unconfirmed" and remaining_follow_ticks:
                    next_drop = None
                    for drop in candidates:
                        current = observation.live_drop(drop)
                        if current is None:
                            continue
                        if drop._drop_key not in followed:
                            next_drop = drop, current, None
                            break
                        prior = followed[drop._drop_key]
                        if prior is not None:
                            landings.append(drop)
                            if prior.relocated(entities.actors, current):
                                next_drop = drop, current, prior
                    if next_drop is None and not followed and observation.storage_attempt is not None:
                        return result
                    if next_drop is not None and self._direction_allowed(False):
                        drop, current, previous = next_drop
                        if (self.prefer_current and not followed and len(candidates) > 1
                                and observation.drop_origin_route is None):
                            attempt = await self._approach_drop_origin(observation, remaining_follow_ticks, deadline.when())
                            if attempt is not None:
                                if attempt.phase != "idle" or observation.drop_origin_route.input_release_unconfirmed:
                                    return observation.result()
                                remaining_follow_ticks = max(0, remaining_follow_ticks - attempt.charged_ticks)
                                continue
                        if (cutoffs.follow_start is None
                                and drop.reported_velocity and drop.reported_velocity[1] > 0
                                and entities.actors.item_footing(current)[1] is False):
                            # A newly launched item can pass through pickup range before
                            # landing outside it. Save the approach for its landing.
                            loop = asyncio.get_running_loop()
                            if landing_until is None:
                                landing_until = loop.time() + .8
                                if pickup_deadline is not None:
                                    landing_until = min(landing_until, pickup_deadline)
                            if loop.time() < landing_until:
                                await self._wait_for_pickup_change(observation, landing_until, landings=(current,))
                                continue
                        if progress is not None:
                            # Interrupted motion may never report its submitted frames.
                            progress.mark_pickup(True)
                        followed[drop._drop_key] = await self._pursue_drop(
                            observation, drop, current, previous, remaining_follow_ticks, deadline.when())
                        attempt = observation.follow
                        if attempt.phase != "idle":
                            return observation.result()
                        remaining_follow_ticks = max(0, remaining_follow_ticks - attempt.charged_ticks)
                        pickup_moved |= bool(attempt.charged_ticks)
                        if progress is not None:
                            progress.mark_pickup(pickup_moved)
                        continue
                if not await self._wait_for_pickup_change(observation, pickup_deadline, landings=landings):
                    return pickup_cutoff_result()

        with observation.watch() as watcher:
            action = asyncio.create_task(mine_and_wait())
            timed_out = dimension_changed = False
            try:
                async with deadline:
                    done, _ = await asyncio.wait((watcher, action), return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    await watcher
                if observation.end_packet == b.DisconnectPacket.ID:
                    raise ConnectionError("server disconnected while collecting a block")
                if observation.end_packet == b.ChangeDimensionPacket.ID:
                    dimension_changed = True
                elif observation.end_packet is not None:
                    if observation.after is None:
                        blocks.require_life(epoch)
                else:
                    return self._finish(await action)
            except TimeoutError:
                if not deadline.expired():
                    raise
                timed_out = True
            finally:
                if not action.done():
                    action.cancel()
                # Keep observing actual break and Take packets through the owned
                # mining, movement or storage cleanup, not only storage detours.
                await asyncio.gather(action, return_exceptions=True)
                if timed_out:
                    observation.settle(timed_out=True)
                if observation.started:
                    self._publish(observation.result(timed_out=timed_out, dimension_changed=dimension_changed))
            return self._finish(observation.result(timed_out=timed_out, dimension_changed=dimension_changed))
