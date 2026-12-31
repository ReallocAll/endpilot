"""Execute a proved edit and account for actual receipts and replacement plans."""

from __future__ import annotations
from ._movement_intent import FrameIntent, JumpIntent, MotionOverride, Steering, SubmissionChecks
from ._route_input import can_release_input

import asyncio
import math



from ._route_motion import _StraightWalkUnsafe

from ._navigation_goals import _placement_blocked, _tower_column
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _REST_SPEED


class EditAttempt:
    """Revalidate one edit through transport handoff, server receipt and tower landing."""

    def __init__(self,owner):
        self.owner = owner
        self.revoked = False
        self.tower_sneak = False

    @property
    def deadline(self) -> float:
        # Edit-capable routes have a finite action timeout.
        return self.owner.budget.deadline

    def record_mining_release(self, receipt):
        self.owner.mining.observed(receipt)

    def record_confirmed_effect(self):
        self.owner.edits.confirm_effect()

    async def run(self, edit):
        self.edit = edit
        self.tower = self.edit._tower_landing
        # The stock vertical jump can return to its original floor in 12 frames.
        self.required_frames = 14 if self.tower is not None else 2 if self.edit.kind == "dig" else 1
        if self.owner.budget.remaining < self.required_frames or (
            self.tower is not None and self.owner.budget.loop.time() + self.required_frames * 0.05 > self.owner.budget.deadline
        ):
            return self.owner.outcome("budget")
        self.protected_digs = self.owner.world.rules._resolve_dimensions(self.owner.world.dimension).protected_digs

        if self.dig_is_protected():
            return self.owner.outcome("unreachable")
        self.origin_task = asyncio.current_task()
        self.initial_cancellations = self.origin_task.cancelling()
        self.checked_position = None
        # Deliver a synchronous observer's cancellation before scheduling the edit.
        await asyncio.sleep(0)
        if (result := self.owner.interrupted()) is not None:
            return result
        self.tower_launch = None
        self.tower_contact = False
        self.tower_rest_frames = 0
        self.tower_pose = None
        self.tower_origin = None
        self.tower_sequence = None
        self.tower_landing = None

        try:
            return await self.drive()
        finally:
            if self.tower_sneak and self.owner.controls.release_sneak:
                self.owner.actor.steer_sneak(False)

    def dig_is_protected(self):
        if self.edit.kind != "dig" or not self.protected_digs:
            return False
        if self.edit.position in self.protected_digs:
            return True
        target = self.owner.world.blocks._navigation_dig_target(self.edit.position)
        return target is not None and any(part.position in self.protected_digs for part in target[1])

    def tower_column_clear(self, placed=False):
        if _tower_column(self.owner.world.blocks, self.edit.stance, placed=placed) is not True:
            return False
        x, y, z = self.edit.stance
        boxes = tuple(self.owner.actor._navigation_placement_boxes(self.owner.world.blocks, unresolved_near=self.edit.position))
        return not any(_placement_blocked((x, level, z), boxes) for level in range(y, y + 4))

    def tower_support(self):
        state = self.owner.world.blocks.ordinary_block_state(self.edit.position)
        return (
            self.owner.edits.edit_submitted
            and state is not None
            and state.name == self.edit.block_name
            and self.tower_column_clear(placed=True)
        )

    def tower_pose_current(self):
        position = self.owner.actor.input_position
        if (
            not self.owner.dimension_is_current()
            or not can_release_input(self.owner)
            or not self.owner.actor._standard_ground_motion(self.owner.world.blocks, owns_sneak=self.tower_sneak)
            or self.owner.actor._navigation_ascent_boost(self.owner.world.blocks) != 0
            or self.owner.reports.teleport_pending is not None
            or not self.owner.actor._matches_jump_pose(self.tower_pose, owns_sneak=self.tower_sneak)
            or position is None
            or math.dist(position[::2], self.tower_origin[::2]) > _POSE_TOLERANCE
            or self.owner.motion.velocity[0]
            or self.owner.motion.velocity[2]
        ):
            return False
        if self.owner.actor._positions.sequence == self.tower_sequence:
            return True
        grounding = self.owner.reports.server_grounding
        return (
            grounding is not None
            and self.owner.actor.position is grounding[2]
            and grounding[0] >= self.tower_launch
            and grounding[1]
            and self.tower_support()
            and self.owner.actor._at_standing_height(self.tower[1], tolerance=0.001)
        )

    def _within_stance(self, position):
        if (self.owner.surfaces.at_center(self.edit.stance, position[0], position[2])
                and self.owner.surfaces.horizontal_speed() < _REST_SPEED):
            return True
        # A grounded correction can shift the player during an active break.
        # Keep the original START alive only on a clear, supported coast
        # inside the same stance. Never extend this to a new submission.
        if (self.edit.kind != "dig" or not self.owner.edits.edit_submitted
                or self.owner.reports.observed_ground is not True
                or self.owner.motion.fall_velocity is not None):
            return False
        terrain = self.owner.world.blocks.terrain
        feet = self.owner.actor._input_feet()
        if feet is None or not terrain.dry_footprint(feet):
            return False
        vx, _, vz = self.owner.motion.velocity
        stop = (feet[0] + vx / (1 - _GROUND_FRICTION), feet[1], feet[2] + vz / (1 - _GROUND_FRICTION))
        if (not all(map(math.isfinite, stop))
                or math.floor(stop[0]) != self.edit.stance[0] or math.floor(stop[2]) != self.edit.stance[2]):
            return False
        # The block being removed cannot be part of the supporting floor.
        x, y, z = self.edit.position
        if (y == self.edit.stance[1] - 1
                and all(min(a, b) - _PLAYER_HALF_WIDTH < cell + 1 and max(a, b) + _PLAYER_HALF_WIDTH > cell
                        for a, b, cell in zip(feet[::2], stop[::2], (x, z)))):
            return False
        return terrain.dry_footprint(stop) and terrain.level_walk_clearance(feet, stop) is True

    def valid_stance(self):
        position = self.owner.actor.input_position
        if not (
            self.origin_task.cancelling() <= self.initial_cancellations
            and self.owner.dimension_is_current()
            and not self.owner.actor._stop_requested
            and not self.owner.expired()
            and (
                self.owner.goal_spec.follow_wake is None
                or self.owner.actor._navigation_entity_feet(self.owner.cursor.goal, self.owner.goal_spec.instances) is not None
            )
            and self.owner.actor._can_send_input
        ):
            return False
        if self.tower_launch is not None:
            return self.tower_pose_current()
        return (
            self.owner.actor._stationary_mining_pose() is not None
            and self.owner.reports.teleport_pending is None
            and self.owner.reports.observed_ground is not False
            and position is not None
            and self.owner.actor._foot_cell(position) == self.edit.stance
            and self.owner.actor._at_standing_height(self.edit.stance[1])
            and self._within_stance(position)
            and self.owner.world.blocks.terrain.flat_stance(self.edit.stance, allow_vegetation=True) is True
            and (
                self.tower is None
                or (self.owner.reports.observed_ground is True
                    or self.owner.reports.observed_ground is None
                    and self.owner.actor._supported_stationary_input(
                        self.owner.world.blocks, owner="navigation") is not None)
                and not any(self.owner.motion.velocity[::2])
                and self.owner.actor._at_standing_height(self.edit.stance[1], tolerance=0.001)
                and self.owner.motion.pending_landing is None
                and self.owner.motion.fall_velocity is None
                and not self.owner.motion.jump_was_pressed
                and self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                and self.owner.actor._navigation_ascent_boost(self.owner.world.blocks) == 0
                and self.owner.actor._ordinary_prediction_pose() is not None
                and self.tower_column_clear()
            )
        )

    def proof_current(self, current_goal, resources, *, in_launch=False):
        proof = self.owner.cursor.active.candidate
        return ((in_launch or proof.expected_eye is None
                     or self.owner.actor.input_position == proof.expected_eye)
                and self.owner.planner.edit_proof_current(
                    proof.stamp, current_goal, resources, owns_sneak=in_launch and self.tower_sneak))

    def validate_edit(self, owned_request):
        if self.revoked or not self.valid_stance():
            return False
        resources = self.owner.planner.edit_resources(self.owner.planner.search_rules(), owned_request)
        planner = self.owner.planner
        if self.tower_launch is not None:
            return (self.owner.actor._tower_above_placement(self.tower)
                    and self.tower_column_clear()
                    and self.proof_current(planner.resolve_search_goal(self.owner.cursor.goal), resources, in_launch=True))
        if (self.owner.actor.input_position != self.checked_position
                or not self.proof_current(planner.resolve_search_goal(self.owner.cursor.goal), resources)):
            self.revoked = True
            return False
        return not self.owner.expired()

    async def refresh_edit(self):
        edits = self.owner.edits
        if self.revoked:
            return False
        while self.valid_stance():
            position = self.owner.actor.input_position
            bounds = self.owner.planner.search_rules()
            resources = self.owner.planner.edit_resources(bounds, None)
            current_goal = self.owner.planner.resolve_search_goal(self.owner.cursor.goal)
            goal_met, _ = self.owner.world.graph.check_goal(
                current_goal, self.edit.stance, eye=position, visibility_standing=self.owner.planner.visibility_standing
            )
            if goal_met is not True and self.proof_current(current_goal, resources):
                self.checked_position = position
                return not self.owner.expired()
            revised = await self.owner.search_live(
                self.edit.stance, current_goal, position, bounds, resources,
                resume=self.owner.cursor.handoffs if edits.digs or edits.placements else (),
            )
            if revised is None:
                continue
            plan = revised.plan
            if goal_met is True or plan.status != "found" or not plan.edits or plan.edits[0] != self.edit:
                self.revoked = True
                edits.replacement = revised
                return False
            self.owner.cursor.active.renew_edit(revised)
            self.checked_position = position
            return not self.owner.expired()
        return False

    def mark_submitted(self, owned_request):
        # A neutral dig or placement can fall between movement guard polls.
        guard = self.owner.callbacks.guard
        if guard is not None and not guard.check():
            return False
        needed = 1 if self.tower_launch is not None else self.required_frames
        if (
            (self.tower_launch is not None and self.owner.edits.edit_submitted)
            or self.owner.budget.remaining < needed
            or self.dig_is_protected()
            or not self.validate_edit(owned_request)
        ):
            return False
        # The 2193/2259 entity geometry sets are deliberately limited. An
        # unmodelled observed actor near an ordinary support placement
        # cannot establish that the destination is clear.
        if (
            self.owner.world.blocks._protocol in (2193, 2259)
            and self.edit.kind == "place"
            and self.tower is None
            and _placement_blocked(
                self.edit.position,
                self.owner.actor._navigation_placement_boxes(self.owner.world.blocks, unresolved_near=self.edit.position),
            )
        ):
            return False
        self.owner.edits.submit(self.edit, self.owner.world.dimension)
        return True

    def tower_surface(self, _x, _z):
        return self.tower[1] + 1.62 if self.tower_support() else None

    async def advance_tower(self, *, takeoff=None, releasing=False):
        room = self.owner.budget.remaining
        if room <= 0 or not releasing and self.owner.expired():
            raise TimeoutError("navigation tower input exhausted")
        launch = self.tower_launch is None
        if launch and takeoff is None:
            raise _StraightWalkUnsafe
        if launch and (room < self.required_frames or self.owner.budget.loop.time() + self.required_frames * 0.05 > self.owner.budget.deadline):
            raise TimeoutError("navigation tower cannot reserve a landing")
        if not launch:
            await asyncio.sleep(0.05)
        pose = self.owner.actor._ordinary_prediction_pose()
        origin = self.owner.actor.input_position
        sequence = self.owner.actor._positions.sequence
        geometry = self.tower_support if self.tower_support() else self.tower_column_clear

        def check(tick):
            if (
                self.owner.actor.input_position is not origin
                or self.owner.actor._ordinary_prediction_pose() != pose
                or self.owner.actor._positions.sequence != sequence
                or not geometry()
                or not (self.tower_pose_current() if releasing else self.valid_stance())
            ):
                raise _StraightWalkUnsafe
            if launch:
                if not takeoff() or not self.validate_edit(None):
                    raise _StraightWalkUnsafe
                self.tower_launch, self.tower_pose, self.tower_origin, self.tower_sequence = tick, pose, origin, sequence
                # The original floor is the unplaced jump's fallback. Keep this
                # obligation even if the writer is interrupted before local commit.
                self.tower_landing = self.owner.actor.reserve_tower_landing()

        try:
            # Jump upright. Hold sneak through the click so usable supports
            # receive a placement instead of opening their interaction UI.
            sneak = not (launch or releasing or self.owner.edits.edit_submitted)
            changed = not launch and sneak != self.owner.actor._sneaking
            if changed:
                self.tower_sneak = True
                self.owner.controls.release_sneak = True
                self.owner.actor.steer_sneak(sneak)
            submit = self.owner.release_frame if releasing else self.owner.send_input
            # A vertical takeoff spends the launch proof even with zero
            # horizontal input. The new support then belongs to landing.
            tick = await submit(FrameIntent(
                steering=Steering(move_vector=(0.0, 0.0), sneak_changed=changed),
                jump=JumpIntent(
                    jump_pressed=launch, jump_surface=self.tower_surface if launch else None,
                    landing_target=(self.edit.stance[1], frozenset({self.edit.stance[::2]})) if launch else None,
                ),
                hooks=SubmissionChecks(on_transport_send=check),
            ), count_motion=launch)
            if changed and not sneak:
                self.owner.controls.release_sneak = False
        except (Exception, asyncio.CancelledError):
            if launch and self.tower_launch is not None and self.owner.actor._ordinary_prediction_pose() == self.tower_pose:
                # Only a frame admitted by our transport check can owe a jump release.
                self.owner.actor.owe_jump_release()
            raise
        if (
            self.tower_pose_current()
            and self.tower_support()
            and self.owner.motion.jump.floor is None
            and (self.owner.actor._at_standing_height(self.tower[1], tolerance=0.001))
        ):
            self.tower_contact |= origin[1] > self.tower[1] + 1.62 or self.owner.actor._positions.sequence != self.tower_sequence
            if origin == self.owner.actor.input_position and self.owner.motion.velocity == (0.0, 0.0, 0.0):
                self.tower_rest_frames += 1
        return tick

    async def advance(self, *, takeoff=None, check_mining=None):
        if self.tower is not None:
            try:
                return await self.advance_tower(takeoff=takeoff)
            except _StraightWalkUnsafe:
                raise TimeoutError("navigation tower pose or clearance changed") from None
        # Keep the input stream active until the server's receipt. Mining reserves release.
        if (
            self.owner.budget.remaining <= int(self.edit.kind == "dig")
            or self.owner.expired()
        ):
            raise TimeoutError("navigation edit input exhausted")
        if not self.valid_stance():
            raise TimeoutError("navigation edit stance changed")
        # Recheck the held dig at transport time. A changed future walk
        # needs a new route after the break, not an early mining release.
        check = None if check_mining is None else lambda tick: check_mining()
        return await self.owner.send_input(FrameIntent(
            steering=Steering(move_vector=(0.0, 0.0)), hooks=SubmissionChecks(on_transport_send=check)))

    async def send_actions(self, actions, *, before_send, build_item_use):
        # START (even coalesced with a previous STOP) uses the business
        # allowance. A release-only mining frame remains sendable on stop.
        submit = (self.owner.send_input if any(action=="START_DESTROY_BLOCK" for action,_,_ in actions)
                  else self.owner.release_frame)
        async with asyncio.timeout(1 if build_item_use is None else None):
            return await self.owner.actor._send_block_actions_owned(
                actions, before_send=before_send, build_item_use=build_item_use, submit=submit)

    async def drive(self):
        if not await self.refresh_edit():
            return self.owner.interrupted() or "unknown"
        try:
            task = await self.owner.actor.route_signals.run_edit(self.owner.interactions.apply_edit(self.edit, self))
            if self.owner.actor._server_disconnected and self.owner.edits.edit_submitted:
                return self.owner.outcome("unknown")
            result = self.owner.interrupted(check_deadline=False)
            if result is not None:
                return result
            result = task.result()
            if isinstance(result, tuple):
                status, reason = result
                return self.owner.outcome(status, reason=reason)
            if result == "confirmed" and self.tower is not None:
                if not (self.tower_contact and self.tower_rest_frames >= 2 and self.tower_pose_current() and self.tower_support()):
                    return "unknown"
                if self.owner.motion.pending_landing is self.tower_landing:
                    self.owner.actor.finish_landing()
                self.owner.travel.accepted_level = self.tower[1]
            if self.owner.expired():
                return self.owner.outcome("unknown" if self.owner.edits.edit_submitted else "budget")
            return result
        finally:
            if self.tower_launch is not None and self.tower_rest_frames < 2 and can_release_input(self.owner):
                for _ in range(2):
                    if self.owner.budget.remaining <= 0 or not can_release_input(self.owner):
                        break
                    try:
                        async with asyncio.timeout(0.1):
                            try:
                                await self.advance_tower(releasing=True)
                            except _StraightWalkUnsafe:
                                await self.owner.release_frame(FrameIntent(override=MotionOverride(hold_position=True)))
                    except TimeoutError:
                        break
