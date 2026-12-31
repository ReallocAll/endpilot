"""Player Controls for the joined player."""

import asyncio
from collections.abc import AsyncIterator, Callable
from math import isclose, isfinite
from time import monotonic
from typing import Literal

from bedrock_protocol import GameType

from ._navigation_interactions import NavigationInteractions
from ._navigation_attempt import NavigationAttempt, NavigationBudget, NavigationRouteView
from .compression import (
    _current_supplied_callback,
)
from .item_user_data import read_item_user_data
from .movement import (
    BlockApproach, FlightResult, Movement, MovementState, PositionObservation, StanceSnapshot, _Control,
)
from .navigation import (
    NavigationEvent, NavigationGoal, NavigationObservation, NavigationPlan, NavigationResult, NavigationRules,
    NavigationStart, NearXZGoal,
)
from .simulation import PlayerSimulationState
from .protocol import _supports_feature


from ._bot_features import joined

class PlayerControls:
    @property
    def player_id(self) -> int:
        if self._session is None or self._session.player_id is None:
            raise RuntimeError("player has not joined")
        return self._session.player_id

    @property
    def spawn_chunk_radius(self) -> int | None:
        """The server's confirmed view radius at spawn, if reported during login."""
        return joined(self._session).chunk_radius

    @property
    def requested_chunk_radius(self) -> int | None:
        """Latest radius sent in a request for this session, in chunks."""
        return joined(self._session).requested_chunk_radius

    @property
    def accepted_chunk_radius(self) -> int | None:
        """Latest server-reported radius for this session, in chunks."""
        return joined(self._session).accepted_chunk_radius

    async def request_chunk_radius(self, radius: int) -> None:
        """Send a radius request. The server reports its own radius separately."""
        await joined(self._session).request_chunk_radius(radius)

    async def wait_for_chunk_radius_update(self, *, timeout: float = 15) -> int:
        """Wait for the next radius reported by BDS, independent of requests."""
        return await joined(self._session).wait_for_chunk_radius_update(timeout)

    @property
    def published_chunk_bounds(self) -> tuple[int, int, int, int] | None:
        """Latest publisher bounds as inclusive chunk coordinates (min_x, max_x, min_z, max_z)."""
        return joined(self._live.blocks).published_bounds

    @property
    def position(self) -> tuple[float, float, float] | None:
        joined(self._live.movement)
        if self._live.owned_dry_session is not None and not self._live.owned_dry_session.allows_ordinary_input():
            return None
        return self._live.movement.position

    @property
    def navigation_start(self) -> NavigationStart | None:
        """Original centered model cell for an unused, valid owned navigation.

        Does not expose a current physical pose or grant ordinary movement.
        """
        session = self._live.owned_dry_session
        return None if session is None else session.navigation_start()

    @property
    def navigation_observation(self) -> NavigationObservation | None:
        """Read the current unconsumed final-input report without resuming input."""
        session = self._live.owned_dry_session
        return None if session is None else session.navigation_observation()

    @property
    def position_observation(self) -> PositionObservation | None:
        """Read the last accepted own position report without sending input."""
        joined(self._live.movement)
        if self._live.owned_dry_session is not None and not self._live.owned_dry_session.allows_ordinary_input():
            return None
        return self._live.movement.position_observation

    @property
    def movement_state(self) -> MovementState:
        """Current predicted motion and inputs, and server grounding, corrections and poses."""
        joined(self._live.movement)
        if self._live.owned_dry_session is not None and not self._live.owned_dry_session.allows_ordinary_input():
            raise PermissionError("owned navigation requires a current observed pose")
        return self._live.movement.state

    def stationary_supported_feet(self) -> tuple[float, float, float] | None:
        """Return current ordinary stopped input feet with proved dry full support.

        This read-only, live geometry witness is not a server ground report or
        a placement/mining receipt. Unknown terrain, incompatible motion or
        pose, or an unconfirmed release yields None; recheck before an action.
        """
        movement, blocks = self._live.movement, self._live.blocks
        joined(movement, blocks)
        return movement.stationary_supported_feet(blocks)

    def stance_snapshot(self) -> StanceSnapshot | None:
        """Read current movement, support and interaction ownership without sending input.

        The snapshot is historical once the client advances. Read it again
        before using its evidence to qualify an action.
        """
        live = self._live
        if (self.session_end is not None or live.movement is None
                or live.blocks is None or live.player_state is None):
            return None
        try:
            movement = self.movement_state
        except PermissionError:
            # An exclusive movement owner may lack a current pose.
            return None
        return StanceSnapshot(movement, self.stationary_supported_feet(),
                              self.interaction_idle, self.health, self.rotation)

    async def observe_stances(
        self, *, timeout: float, interval: float = .1, before_sample: Callable[[], object] | None = None,
    ) -> AsyncIterator[StanceSnapshot]:
        """Sample one connection without claiming movement or sending input.

        A zero timeout requests a single immediate sample. The synchronous
        before_sample hook may raise to interrupt observation. A disconnect,
        a replaced session or unavailable motion state ends iteration.
        """
        if not isfinite(timeout) or timeout < 0 or not isfinite(interval) or interval <= 0:
            raise ValueError("invalid stance observation deadline or interval")

        def connection():
            try:
                return None if self.session_end is not None else self.packets
            except (ConnectionError, RuntimeError):
                return None

        original = connection()
        if original is None:
            return
        deadline = monotonic() + timeout
        while connection() is original:
            if before_sample is not None:
                before_sample()
                if connection() is not original:
                    return
            sample = self.stance_snapshot()
            if sample is None or (timeout and monotonic() >= deadline):
                return
            yield sample
            if connection() is not original or deadline - monotonic() <= interval:
                return
            await asyncio.sleep(interval)
            if monotonic() >= deadline:
                return

    @property
    def movement_prediction_enabled(self) -> bool:
        """Read this session's setting, or the setting for the next join."""
        movement = self._live.movement
        return self._initial_movement_prediction_enabled if movement is None else movement.prediction_enabled

    async def set_movement_prediction_enabled(self, enabled: bool) -> None:
        """Change prediction for the joined, synchronized and standing player."""
        if type(enabled) is not bool:
            raise TypeError("enabled must be bool")
        movement, player_state = self._live.movement, self._live.player_state
        joined(movement, player_state)
        await movement.set_prediction_enabled(enabled, player_state)

    def capture_simulation_state(self) -> PlayerSimulationState | None:
        """Copy a synchronized standing survival pose and nearby known terrain.

        The snapshot supports offline prediction from rest on observed dry
        surfaces with calibrated ordinary movement. Return None whenever the
        current pose or its immediate support is unconfirmed.
        Pausing online prediction leaves the server evidence requirement in
        place. Previously captured snapshots remain usable. This query sends
        no packets.
        """
        movement, blocks, player = self._live.movement, self._live.blocks, self._live.player_state
        ended = self._session_end_state
        if (self.protocol.number != 2225 or self.game_mode != GameType.SURVIVAL
                or movement is None or blocks is None or player is None
                or (ended is not None and ended.result is not None)
                or player.packets._reader_end_result()[0] or not player._gap_jump_allowed()):
            return None
        width, height = player._collision_size
        if (width is None or height is None or not isclose(width, 0.6, abs_tol=.001)
                or not isclose(height, 1.8, abs_tol=.001)):
            return None
        walk_speed = player.abilities.walk_speed
        if walk_speed is None or not isclose(walk_speed, 0.1, rel_tol=0, abs_tol=1e-6):
            return None
        return movement._capture_simulation_state(blocks, (width, height))

    def _usable_elytra(self) -> bool:
        if self._live.inventory is None or self._session is None:
            return False
        chest = self._live.inventory.armor_slots.get(1)
        if (chest is None or int(chest.stack_size) != 1
                or self._session.item_names.get(int(chest.id)) != "minecraft:elytra"):
            return False
        try:
            damage = read_item_user_data(bytes(chest.user_data_buffer)).get("Damage", int(chest.aux_value))
        except ValueError:
            return False
        # Vanilla elytra has 432 durability and stops working with one point left.
        return isinstance(damage, int) and 0 <= damage < 431

    async def set_gliding(self, gliding: bool) -> int | None:
        """Submit ordinary elytra input and return its tick when a request was sent.

        A start requires usable elytra in the observed chest slot and an observed
        fall. Read movement_state.gliding for the server's subsequent pose.
        """
        if gliding is True:
            self._require_inventory_enabled()
        return await joined(self._live.movement).set_gliding(gliding, self._usable_elytra)

    async def set_crawling(self, crawling: bool) -> int | None:
        """Request crawl under a known low roof or stand where there is clearance.

        Return the submitted tick when a request was sent. Read
        movement_state.crawling for the server's subsequent pose.
        """
        joined(self._live.movement, self._live.blocks)
        return await self._live.movement.set_crawling(crawling, self._live.blocks)

    @property
    def manual_move_vector(self) -> tuple[float, float] | None:
        """Stored local (strafe, forward) input, not the direction sent for a target.

        None means no manual input is held; (0.0, 0.0) is a neutral input.
        Reading it does not send or wait for an input frame.
        """
        return joined(self._live.movement).manual_move_vector

    def get_control_state(self, control: _Control) -> bool:
        """Read whether a manual key is held without sending input."""
        return joined(self._live.movement).get_control_state(control)

    async def set_control_state(self, control: _Control, pressed: bool) -> None:
        """Hold or release forward, back, left, right, sprint, sneak, or jump."""
        await joined(self._live.movement).set_control_state(control, pressed)

    async def clear_control_states(self) -> None:
        """Release all manual keys and neutralize the held movement vector."""
        await joined(self._live.movement).clear_control_states()

    async def set_move_vector(self, strafe: float, forward: float) -> None:
        """Hold directional input until replaced or released. Positive means left or forward."""
        await joined(self._live.movement).set_move_vector(strafe, forward)

    async def move_to(self, position: tuple[float, float, float]) -> None:
        """Set a same-level feet target and steer to rest on the scheduled inputs."""
        await joined(self._live.movement).move_to(position)

    async def wait_for_position_sync(self, timeout: float = 15) -> tuple[float, float, float]:
        return await joined(self._live.movement).wait_for_position_sync(timeout)

    @property
    def rotation(self) -> tuple[float, float]:
        """Local input facing as (pitch, yaw) in degrees."""
        return joined(self._live.movement).rotation

    async def set_rotation(self, pitch: float, yaw: float) -> None:
        """Set the facing for subsequent input frames, with positive pitch looking down."""
        joined(self._live.movement)
        self._live.movement.set_rotation(pitch, yaw)

    async def set_rotation_and_wait(
        self, pitch: float, yaw: float, *, max_step: tuple[float, float] | None = None,
        timeout: float | None = 15,
    ) -> int | None:
        """Set Bedrock facing and wait for the input frame carrying the target.

        ``max_step`` optionally limits pitch and yaw in positive finite degrees
        per submitted frame. A limit that cannot advance at protocol angle
        precision raises ValueError. Return the client tick or None if superseded.
        """
        return await joined(self._live.movement).set_rotation_and_wait(pitch, yaw, max_step=max_step, timeout=timeout)

    def _look_origin(
        self, movement: Movement, source: Literal["input", "head"],
    ) -> tuple[float, float, float] | None:
        if source == "input":
            return None
        pose = self._own_view_pose(movement, source)
        if pose is None:
            raise RuntimeError("observed head position is unavailable")
        return pose[0]

    async def look_at(
        self, target: tuple[float, float, float], *, source: Literal["input", "head"] = "input",
    ) -> tuple[float, float]:
        """Aim at a world point on subsequent input frames and return (pitch, yaw).

        The default uses the movement input position. Use source="head" for the
        observed head of a grounded standing or sneaking player. If that pose is
        unavailable, raise RuntimeError before changing the aim.
        """
        movement = self._live.movement
        joined(movement)
        return await movement.look_at(target, origin=self._look_origin(movement, source))

    async def look_at_and_wait(
        self, target: tuple[float, float, float], *, source: Literal["input", "head"] = "input",
        max_step: tuple[float, float] | None = None, timeout: float | None = 15,
    ) -> int | None:
        """Aim using the same sources as look_at and wait for the input submission.

        Resolve the target angles once. With ``max_step``, use the same per-frame
        pitch and yaw limits as set_rotation_and_wait. Return the submitted client
        tick, or None if replaced before submission. A timeout raises TimeoutError.
        """
        movement = self._live.movement
        joined(movement)
        return await movement.look_at_and_wait(target, origin=self._look_origin(movement, source),
                                              max_step=max_step, timeout=timeout)

    async def walk_forward(self, ticks: int = 24) -> int:
        return await joined(self._live.movement).walk_forward(ticks)

    async def walk_backward(self, ticks: int = 24) -> int:
        """Walk opposite the facing direction; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).walk_backward(ticks)

    async def strafe_left(self, ticks: int = 24) -> int:
        """Move left without turning; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).strafe_left(ticks)

    async def strafe_right(self, ticks: int = 24) -> int:
        """Move right without turning; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).strafe_right(ticks)

    async def walk_forward_left(self, ticks: int = 24) -> int:
        """Move diagonally forward-left; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).walk_forward_left(ticks)

    async def walk_forward_right(self, ticks: int = 24) -> int:
        """Move diagonally forward-right; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).walk_forward_right(ticks)

    async def walk_backward_left(self, ticks: int = 24) -> int:
        """Move diagonally backward-left; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).walk_backward_left(ticks)

    async def walk_backward_right(self, ticks: int = 24) -> int:
        """Move diagonally backward-right; return submitted frames, not BDS acceptance."""
        return await joined(self._live.movement).walk_backward_right(ticks)

    async def set_sneaking(self, sneaking: bool) -> int:
        """Submit the held sneak state and return the client tick, not BDS acceptance."""
        return await joined(self._live.movement).set_sneaking(sneaking)

    async def set_sprinting(self, sprinting: bool) -> int:
        """Hold the sprint key for later forward input; return a submitted tick."""
        return await joined(self._live.movement).set_sprinting(sprinting)

    async def set_flying(self, flying: bool) -> None:
        """Submit a flight switch if authorized and the target has changed."""
        joined(self._live.movement, self._live.player_state)
        await self._live.movement.set_flying(flying, self._live.player_state)

    async def fly_to(
        self, feet_position: tuple[float, float, float], *,
        horizontal_tolerance: float = 0.35, vertical_tolerance: float = 0.35, ticks: int = 160,
    ) -> FlightResult:
        """Fly a short, clear path in Creative and release input to hover near the target."""
        joined(self._live.movement, self._live.player_state, self._live.blocks)
        return await self._live.movement.fly_to(
            self._live.blocks, self._live.player_state, feet_position,
            horizontal_tolerance=horizontal_tolerance, vertical_tolerance=vertical_tolerance, ticks=ticks,
        )

    @property
    def is_swimming(self) -> bool | None:
        """Latest local-player swim metadata, or None until the server reports it."""
        return joined(self._live.movement).swimming

    async def set_swimming(self, swimming: bool) -> int | None:
        """Submit a swim transition and return its input tick.

        Starting requires water observed in the player's center column.
        Return None when no frame was needed or water was unconfirmed.
        Server acceptance is observed separately through `is_swimming`.
        """
        joined(self._live.movement, self._live.blocks)
        return await self._live.movement.set_swimming(
            swimming, water_contact=self._live.blocks.terrain.water_contact, mounted=lambda: self.vehicle is not None,
        )

    async def jump(self) -> int:
        """Submit a jump press; return its tick, not confirmed server movement."""
        return await joined(self._live.movement).jump()

    async def jump_forward(self, ticks: int = 24) -> int:
        """Jump once during forward walking; return submitted moving frames."""
        return await joined(self._live.movement).jump_forward(ticks)

    async def sprint_jump_forward(self, runup_ticks: int = 8, ticks: int = 24) -> int:
        """Sprint for a run-up, jump, and keep carrying forward in one input window."""
        return await joined(self._live.movement).sprint_jump_forward(runup_ticks, ticks)

    async def hop_forward(self, ticks: int = 32) -> int:
        """Repeat forward hops on level ground; return submitted moving frames."""
        return await joined(self._live.movement).hop_forward(ticks)

    async def hop_backward(self, ticks: int = 32) -> int:
        """Repeat backward hops on level ground; return submitted moving frames."""
        return await joined(self._live.movement).hop_backward(ticks)

    async def hop_left(self, ticks: int = 32) -> int:
        """Repeat left-strafing jumps on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_left(ticks)

    async def hop_right(self, ticks: int = 32) -> int:
        """Repeat right-strafing jumps on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_right(ticks)

    async def hop_forward_left(self, ticks: int = 32) -> int:
        """Repeat forward-left hops on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_forward_left(ticks)

    async def hop_forward_right(self, ticks: int = 32) -> int:
        """Repeat forward-right hops on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_forward_right(ticks)

    async def hop_backward_left(self, ticks: int = 32) -> int:
        """Repeat backward-left hops on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_backward_left(ticks)

    async def hop_backward_right(self, ticks: int = 32) -> int:
        """Repeat backward-right hops on level ground; return submitted frames."""
        return await joined(self._live.movement).hop_backward_right(ticks)

    async def jump_backward(self, ticks: int = 24) -> int:
        """Jump once during backward walking; return submitted moving frames."""
        return await joined(self._live.movement).jump_backward(ticks)

    async def jump_forward_left(self, ticks: int = 24) -> int:
        """Jump diagonally forward-left; return submitted moving frames."""
        return await joined(self._live.movement).jump_forward_left(ticks)

    async def jump_forward_right(self, ticks: int = 24) -> int:
        """Jump diagonally forward-right; return submitted moving frames."""
        return await joined(self._live.movement).jump_forward_right(ticks)

    async def jump_backward_left(self, ticks: int = 24) -> int:
        """Jump diagonally backward-left; return submitted moving frames."""
        return await joined(self._live.movement).jump_backward_left(ticks)

    async def jump_backward_right(self, ticks: int = 24) -> int:
        """Jump diagonally backward-right; return submitted moving frames."""
        return await joined(self._live.movement).jump_backward_right(ticks)

    async def jump_left(self, ticks: int = 24) -> int:
        """Jump once while strafing left; return submitted moving frames."""
        return await joined(self._live.movement).jump_left(ticks)

    async def jump_right(self, ticks: int = 24) -> int:
        """Jump once while strafing right; return submitted moving frames."""
        return await joined(self._live.movement).jump_right(ticks)

    async def stop_moving(self) -> None:
        """Stop active input; experimental navigation does not prove physical rest.

        For an active experimental action, wait for submission to cease.
        Reentrant calls from that action or its reader request the stop
        without waiting for their own completion.
        """
        joined(self._live.movement)
        if self._live.owned_dry_session is not None:
            callback = _current_supplied_callback(self)
            supplied = self._attempt.supplied if self._attempt is not None else None
            if callback is not None and (callback.transport() is not supplied or callback.finished.is_set()):
                return
            if await self._live.owned_dry_session.stop(wait=callback is None):
                return
        await self._live.movement.stop_moving()

    async def follow_entity(self, runtime_id: int, *, ticks: int = 80,
                            stop_distance: float = 1.5) -> int:
        """Follow the latest server-observed actor position for a bounded time."""
        joined(self._live.movement, self._live.entities)
        return await self._live.movement.follow_entity(
            self._live.entities, runtime_id, ticks=ticks, stop_distance=stop_distance
        )

    def switch_follow_target(self, runtime_id: int) -> None:
        """Redirect an active follow to another actor on the next input frame."""
        joined(self._live.movement)
        self._live.movement.switch_follow_target(runtime_id)

    def plan_navigation(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules()) -> NavigationPlan:
        """Plan one search window from the current feet block without sending packets.

        A partial plan ends at an observed waypoint for a later search.
        Conditional terrain edits use the allowed counts and observed survival inventory.
        """
        joined(self._live.movement, self._live.blocks)
        return self._live.movement.plan_navigation(self._live.blocks, goal, rules, edit_resources=NavigationInteractions(self).resources)

    async def plan_navigation_async(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules(),
                                    timeout: float | None = None, guard=None) -> NavigationPlan:
        """Plan one observed search window while allowing the connection to process packets.

        No input or terrain requests are sent. A changed pose, goal, terrain or
        planning resource invalidates the read-only search (status unknown).
        A finite timeout returns budget when exhausted. A synchronous guard must
        return True at every search slice; refusal returns unknown. Cancellation propagates.
        A read-only plan is never implicitly used by another action. Use
        navigation_attempt() to explicitly prepare and execute one candidate.
        """
        joined(self._live.movement, self._live.blocks)
        return await self._live.movement.plan_navigation_async(
            self._live.blocks,goal,rules,edit_resources=NavigationInteractions(self).resources,timeout=timeout,guard=guard)

    def navigation_attempt(self, *, rules: NavigationRules = NavigationRules(), ticks: int = 160,
                           timeout: float = 15, guard=None) -> NavigationAttempt:
        """Bind static ordinary candidate selection and one execution to a common budget.

        Preparing a candidate sends no input. Only a current proposal made
        by this attempt can execute, and its search cost is charged once.
        """
        joined(self._live.movement, self._live.blocks)
        if self._live.owned_dry_session is not None:
            raise RuntimeError("owned dry navigation does not accept prepared ordinary routes")
        return NavigationAttempt(self._live.movement, self._live.blocks, rules=rules, ticks=ticks,
                                 timeout=timeout, guard=guard, interactions=NavigationInteractions(self))

    async def navigate(self, goal: NavigationGoal, *, rules: NavigationRules = NavigationRules(),
                       ticks: int = 160, timeout: float = 15, follow: bool = False,
                       on_plan: Callable[[NavigationPlan], None] | None = None,
                       on_event: Callable[[NavigationEvent], None] | None = None,
                       route_guard: Callable[[NavigationRouteView], bool] | None = None) -> NavigationResult:
        """Plan from the actual start, then move while rechecking terrain and the goal.

        After settling at a partial plan's waypoint, advance the horizontal
        search window. When a route needs missing announced terrain, request
        it and replan once observed. The starting vertical bounds, expansion
        limit, frame budget and timeout apply throughout the action. Reached
        means the latest stance satisfies the goal. A later interaction has
        its own server response.

        With terrain edits enabled, navigation can move a confirmed carried
        stack into the hotbar and select it. It replans after an observed break
        or a placement confirmed by both the world and the inventory. An
        uncertain edit ends with unknown. Explicit refusals return rejected
        with a reason.

        Use rules.open_passages to authorize ordinary wooden door lower halves
        or fence gates in the starting dimension. Navigation opens them with
        an observed empty hand and tries to restore their original state.

        With a top-level EntityNearGoal, follow=True keeps the action active after arrival.
        It holds the movement lock and sends no inputs while the route remains
        settled in range. It can replan for the same observed actor with the
        remaining budget. An observed death of that actor ends the follow with
        unknown. At the deadline, reached requires a confirmed arrival
        and a current stance that still matches the goal.

        If supplied, on_plan runs synchronously each time this call adopts a
        route, before sending movement for it. Returning lets a stop scheduled
        by the observer take effect before the new route sends input. Callback
        exceptions propagate after movement cleanup.

        route_guard(view) receives a NavigationRouteView. Its nodes are empty
        during planning, the full route after on_plan and the remaining suffix
        during execution. Only True continues. Refusal requests stop and release.

        If supplied, on_event synchronously observes this call's searches,
        route changes and outcome. Observer exceptions go to the event loop's
        exception handler. Time spent observing before completion counts
        toward timeout.
        """
        if self._live.owned_dry_session is not None:
            if rules != NavigationRules() or follow or on_plan is not None or on_event is not None or route_guard is not None:
                return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
            return await self._live.owned_dry_session.navigate(goal, ticks=ticks, timeout=timeout)
        joined(self._live.movement, self._live.blocks)
        return await self._live.movement.navigate(
            self._live.blocks, goal, rules, NavigationBudget.start(ticks, timeout),
            follow=follow, on_plan=on_plan, on_event=on_event,
            route_guard=route_guard, interactions=NavigationInteractions(self),
        )

    async def navigate_dry_waypoints(
        self, goals: tuple[NearXZGoal, ...], *, ticks: int = 160, timeout: float = 15,
    ) -> NavigationResult:
        """Submit an ordered set of local dry goals in one experimental action.

        All legs must fit one observed, same-height window and share the frame
        budget. Model endpoints are not confirmed arrivals or fresh positions.
        The ordinary navigation backend is not used as a fallback.
        """
        if self._live.owned_dry_session is None:
            return NavigationResult("unknown", 0, reason="owned_navigation_required")
        return await self._live.owned_dry_session.navigate(goals, ticks=ticks, timeout=timeout, ordered=True)

    def _ability(self, index) -> bool | None:
        player = self._live.player_state
        if player is not None:
            mask = 1 << int(index)
            if player.abilities.abilities_set & mask:
                return bool(player.abilities.ability_values & mask)
        return None

    def _navigation_passage_permission(self) -> bool | None:
        return self._ability(self.protocol.binding.AbilitiesIndex.DOORS_AND_SWITCHES)

    def _ordinary_survival_actions_supported(self):
        number = self.protocol.number
        return (_supports_feature(number, "ordinary_survival_actions")
                and (number == 2225 or self._live.blocks is not None
                     and self._live.blocks._verified_vanilla_palette_protocol == number
                     and self._live.blocks.hashed_runtime_ids and not self._live.blocks._custom_blocks))

    def _navigation_edit_permission_denied(self, kind):
        ability = self.protocol.binding.AbilitiesIndex
        return self._ability(ability.MINE if kind == "dig" else ability.BUILD) is False

    async def approach_block(self, position: tuple[int, int, int], *,
                             ticks: int = 160, search_radius: int = 8,
                             vertical_radius: int = 4) -> BlockApproach:
        """Reach a horizontal face of an observed block over several levels.

        The search stays within search_radius blocks along each horizontal axis
        and within vertical_radius levels vertically from the start. Each edge
        changes height by at most one block and needs observed clearance and suitable support.
        A descent needs two clear, supported lower columns. Each ascent can
        submit one ordinary jump and needs overhead clearance in both columns.
        Movement and each server landing confirmation share the frame budget.

        On predicted arrival, return the feet block and Bedrock face ready for
        a subsequent interaction. The result counts submitted moving frames.
        Other outcomes report insufficient terrain
        evidence, no route in bounds, an explicit stop or budget exhaustion.
        """
        joined(self._live.movement, self._live.blocks)
        return await self._live.movement.approach_block(
            self._live.blocks, position, ticks=ticks, search_radius=search_radius, vertical_radius=vertical_radius,
        )
