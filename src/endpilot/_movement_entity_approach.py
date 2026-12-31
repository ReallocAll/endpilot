"""Entity Approach within one Movement input owner."""

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from ._drop_attempt import _DropAttempt
from ._route_motion import _WalkInterrupted
from ._navigation_attempt import NavigationBudget
from ._movement_intent import FrameIntent, Steering, SubmissionChecks

from .entities import Entities
from .entity_state import EntityState
from .navigation import Cell, EntityNearGoal, NavigationResult, NavigationRules, Point, _collection_rules
from .simulation import (
    _PLAYER_HALF_WIDTH,
)


from ._movement_types import (
    _FollowTargetLost, _DROP_PICKUP_RADIUS
)


# Stock item centers rest an eighth of a block above a full support.
_ITEM_HALF = .125
_LEDGE_RADIUS = math.hypot(_DROP_PICKUP_RADIUS, 1 + _ITEM_HALF)


def _below_pickup_plane(anchor: Point, feet_y: float) -> bool:
    """Horizontal tracking cannot establish pickup from a higher stance."""
    return anchor[1] < feet_y


@dataclass(slots=True)
class PickupTarget:
    """One bound item and its current support proof, shared by search and execution."""

    blocks: object
    actors: object
    target: EntityState
    resolve: Callable
    launch: Cell | None
    descent: bool
    on_route_result: Callable | None
    endpoint: Cell | None = None
    on_parked: Callable[[], None] | None = None
    on_route: Callable[[], None] | None = None

    def adopted(self, plan):
        self.endpoint = plan.endpoint

    def live(self):
        actor = self.resolve(self.target.runtime_id)
        if self.target.same_actor(actor):
            return actor

    async def bind_launch(self, movement, wake, current, budget):
        """Sample both ends under the motion lock, within the original pursuit deadline."""
        while current() and not budget.expired():
            wake.clear()
            movement._require_follow_reader()
            actor = self.live()
            if actor is None:
                return False
            self.launch = movement._pickup_cell(self.blocks)
            if self.launch is not None:
                anchor, _ = self.actors.item_footing(actor)
                self.descent = anchor is not None and _below_pickup_plane(anchor, self.launch[1])
                if self.on_route is not None:
                    self.on_route()
                return True
            if budget.deadline is None:
                return False
            try:
                async with asyncio.timeout_at(budget.deadline):
                    await wake.wait()
            except TimeoutError:
                return False
        return False

    def supported(self, actor):
        anchor, grounded = self.actors.item_footing(actor)
        if anchor is not None:
            x, y, z = map(math.floor, anchor)
            if self.blocks._stance_support((x, y - 1, z)) is True:
                return anchor, grounded
            body = self.actors.cursor_body_for(actor.runtime_id)
            if (grounded is True and anchor[1] == y + _ITEM_HALF and body is not None
                    and body.size == (2 * _ITEM_HALF, 2 * _ITEM_HALF) and body.scale == 1.0):
                # A grounded item can overhang an adjacent full-height support.
                for sx in range(math.floor(anchor[0] - _ITEM_HALF), math.ceil(anchor[0] + _ITEM_HALF)):
                    for sz in range(math.floor(anchor[2] - _ITEM_HALF), math.ceil(anchor[2] + _ITEM_HALF)):
                        if self.blocks._stance_support((sx, y - 1, sz)) is True:
                            return anchor, grounded
        return None, False

    def anchor(self):
        actor = self.live()
        anchor, grounded = self.supported(actor)
        if actor is None or anchor is None:
            return None
        if not _below_pickup_plane(anchor, self.launch[1]):
            return None if self.descent and grounded is not True else anchor
        if grounded is True:
            return anchor
        # A motionless Add is a candidate only on a fully proved dry floor.
        if grounded is None:
            x, y, z = map(math.floor, anchor)
            if (self.blocks._dry_full_support((x, y - 1, z)) is True
                    and self.blocks.terrain.flat_stance((x, y, z), allow_vegetation=True) is True
                    and self.clearance((x + .5, y, z + .5), anchor) is True):
                return anchor

    def route_bounds(self, rules, anchor):
        """Keep the searched height range as the bound item changes support."""
        item_y = math.floor(anchor[1])
        bounds = self.blocks.dimension_bounds
        if bounds is not None and not bounds.min_y <= item_y < bounds.max_y_exclusive:
            return rules, self.descent
        height = abs(item_y - self.launch[1])
        if height > rules.vertical_radius:
            rules = replace(rules, vertical_radius=height)
        return rules, _below_pickup_plane(anchor, self.launch[1])

    def clearance(self, feet, anchor, *, approach=False):
        if _below_pickup_plane(anchor, feet[1]):
            return False
        dx, dz = anchor[0] - feet[0], anchor[2] - feet[2]
        distance = math.hypot(dx, dz)
        if math.dist(feet, anchor) > _DROP_PICKUP_RADIUS:
            # An item on a low shelf can overlap the standing player's
            # pickup area without a walkable lane into the shelf itself.
            # This proves only a waiting stance, never a terminal direction.
            if (approach or distance > _DROP_PICKUP_RADIUS
                    or anchor[1] != feet[1] + 1 + _ITEM_HALF
                    or self.supported(self.live()) != (anchor, True)):
                return False
            terrain = self.blocks.terrain
            standing = terrain.flight_clearance(feet, feet)
            if standing is not True:
                return standing
            base = anchor[1] - _ITEM_HALF
            return terrain.flight_clearance((feet[0], base, feet[2]), (anchor[0], base, anchor[2]),
                                            body_height=2 * _ITEM_HALF, half_width=_ITEM_HALF)
        # A directional approach needs the full standing body swept toward the item.
        scale = 0.0 if distance <= _PLAYER_HALF_WIDTH else 1.0 - _PLAYER_HALF_WIDTH / distance
        sweep = self.blocks.terrain.flight_clearance(feet, (feet[0] + dx * scale, feet[1], feet[2] + dz * scale))
        if approach or sweep is True:
            return sweep
        # Reaching pickup range does not authorize walking into the adjacent
        # column. Prove the current body and a clear, observed item-height
        # gap, then let the server decide whether it awards the pickup.
        standing = self.blocks.terrain.flight_clearance(feet, feet)
        if standing is not True:
            return standing
        return self.blocks.terrain.flight_clearance(feet, (anchor[0], feet[1], anchor[2]),
            body_height=max(.3, anchor[1] - feet[1] + .125))

    async def finish(self, movement, route, budget):
        # This is still the route's lock, stop token, guard and original budget.
        if self.on_route_result is not None:
            self.on_route_result(route, self.endpoint)
        if not route.arrived or budget.remaining <= 0 or budget.expired():
            return

        def resolve(_):
            if movement._stop_requested or budget.expired():
                return None
            cell = movement._pickup_cell(self.blocks)
            if cell is None or self.blocks.terrain.flat_stance(cell, allow_vegetation=True) is not True:
                return None
            actor = self.live()
            anchor, _ = self.supported(actor)
            feet = movement._drop_pickup_stance(anchor, blocks=self.blocks)
            if feet is not None and self.clearance(feet, anchor, approach=True) is True:
                return actor

        if resolve(self.target.runtime_id) is not None:
            await movement._track_actor(self.target.runtime_id, resolve, _PLAYER_HALF_WIDTH, budget,
                                        bound=True, clearance=self.blocks.terrain.flight_clearance)


class EntityApproach:
    async def follow_entity(self, entities, runtime_id: int, *, ticks: int = 80,
                            stop_distance: float = 1.5, _resolve=None,
                            _allowed: Callable[[bool], bool] | None = None,
                            _pickup: _DropAttempt | None = None) -> int:
        """Track an observed actor for up to ticks frames, releasing input on exit.

        Return submitted moving frames, not a server-confirmed arrival.
        The route is not obstacle-aware; a missing actor ends tracking.
        """
        if not math.isfinite(stop_distance) or stop_distance < 0:
            raise ValueError("stop_distance must be finite and nonnegative")
        async with self._action_lock:
            if _allowed is not None and not _allowed(False):
                return 0
            with self._ground_motion():
                budget = NavigationBudget(allowance=ticks, deadline=None)
                if _pickup is not None:
                    _pickup.budget = budget
                return await self._track_actor(runtime_id, _resolve or entities.get, stop_distance, budget,
                                               bound=_pickup is not None, allowed=_allowed)

    async def _track_actor(self, runtime_id, resolve, distance, budget, *, bound, clearance=None, allowed=None):
        step = None
        if not bound:
            self._follow_target_id = runtime_id

        def current():
            return resolve(self._follow_target_id if not bound else runtime_id)

        def validate_step(start: Point, end: Point):
            nonlocal step
            if clearance((start[0], start[1] - 1.62, start[2]), (end[0], end[1] - 1.62, end[2])) is not True:
                raise _FollowTargetLost
            step = start, end

        def guard():
            if (self._stop_requested or budget.expired() or current() is None
                    or allowed is not None and not allowed(bool(budget.movement_frames_handed_off))):
                raise _FollowTargetLost

        def check_direction():
            guard()
            if clearance is not None:
                if step is None or self.input_position is not step[0]:
                    raise _FollowTargetLost
                validate_step(*step)

        async def next_frame(index):
            if allowed is not None and not allowed(bool(budget.movement_frames_handed_off)):
                return None
            actor = current()
            if actor is None:
                return None
            x, y, z = self._positions.input_origin
            forward = math.hypot(actor.position[0] - x, actor.position[2] - z) > distance
            if forward:
                await self.look_at((actor.position[0], y, actor.position[2]))
            return FrameIntent(steering=Steering(forward=forward), hooks=SubmissionChecks(
                before_direction_submit=check_direction if forward else None, before_send=guard,
                validate_step=validate_step if clearance is not None else None,
            ))

        try:
            if budget.remaining > 0 or not bound:
                await self._ground_inputs(budget, next_frame, bound=bound)
        except (_FollowTargetLost, _WalkInterrupted):
            pass
        finally:
            self._follow_target_id = None
        return budget.submitted

    def _drop_pickup_stance(self, anchor: Point | None, *, blocks=None) -> Point | None:
        origin = self.input_position
        if anchor is None or origin is None:
            return None
        cell_x, feet_y, cell_z = self._foot_cell(origin)
        if (not (self._at_standing_height(feet_y)
                 or blocks is not None and self._idle_motion.contact_at(blocks, feet_y) is not None)
                or math.dist((cell_x + 0.5, feet_y, cell_z + 0.5), anchor) > _DROP_PICKUP_RADIUS):
            return None
        return origin[0], feet_y, origin[2]

    def _pickup_cell(self, blocks):
        origin = self.input_position
        if (origin is None or not all(map(math.isfinite, origin)) or not self._ray_pose_current
                or not self._navigation_visibility_standing(supported_blocks=blocks)):
            return None
        cell = self._foot_cell(origin)
        if self._idle_motion.contact_at(blocks, cell[1]) is not None:
            return cell
        return cell if self._navigation_start_is_standing(blocks, cell) else None

    async def _approach_drop(self, blocks, entities: Entities, target: EntityState,
                             resolve: Callable[[int], EntityState | None], *, ticks: int,
                             deadline: float | None, search_radius: int | None = None,
                             on_route: Callable[[], None] | None = None,
                             route_guard=None, rules: NavigationRules | None = None,
                             on_route_result: Callable[[NavigationResult, Cell | None], None] | None = None,
                             _pickup: _DropAttempt | None = None, on_parked: Callable[[], None] | None = None) -> None:
        self._require_prediction()
        if not target.entity_id or ticks <= 0 or not target.same_actor(resolve(target.runtime_id)):
            return
        attempt = _pickup or _DropAttempt()
        attempt.budget = NavigationBudget(allowance=ticks, deadline=deadline)
        pickup = PickupTarget(blocks, entities.actors, target, resolve, None, False,
                              on_route_result, on_parked=on_parked, on_route=on_route)
        rules = _collection_rules(rules, 8 if search_radius is None else search_radius)
        await self._navigate_goal(blocks, EntityNearGoal(target.entity_id, _LEDGE_RADIUS),
                                  rules, attempt.budget, pickup=pickup, route_guard=route_guard,
                                  on_plan=pickup.adopted)
