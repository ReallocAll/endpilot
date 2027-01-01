"""One input pipeline. Only a successful send can publish local motion."""

import asyncio
import math
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ._movement_prediction import GroundOrigin, GroundDrive, UnsafeDescent, predict_ground
from ._movement_wire import InputReceipt, InputKeys, InputSubmission, encode_player_input

from ._movement_state import _ground_release_confirmed
from ._route_motion import (
    _ICE_REST_SPEED,
    _PredictedDescent,
    _StraightWalkUnsafe,
    _WalkInterrupted,
)
from .compression import PacketConnection
from .navigation import (
    Point,
)
from .simulation import (
    _POSE_TOLERANCE,
    _REST_SPEED,
)

if TYPE_CHECKING:
    from .blocks import Blocks


from ._movement_types import (
    _prediction_terrain_known, PredictionStep, _IdleFallStale, _FollowTargetLost, _RouteGoalMoved, _NavigationGroundSpeedLost,
    PredictedLanding, _PredictedJump,
)
from ._movement_intent import (
    JumpIntent, ControlIntent, InteractionInput, FlightIntent, MotionOverride, Steering, GroundConstraints,
    SubmissionChecks, FrameIntent,
)

class FrameWriter:
    """The only writer of input obligations and traversal prediction adjustments."""

    def defer_ground_release(self, tick=None):
        """Leave an unfinished coast to idle input without relaxing an older debt."""
        if self._can_send_input and self._motion.unconfirmed_ground_release_tick is None:
            self._motion.require_ground_release(self._tick if tick is None else tick, unpredicted=True)

    def ground_released_since(self, tick):
        grounding = self._reports.server_grounding
        return (self._positions.sequence != self._reports.external_motion_position_sequence
                and grounding is not None and grounding[2] is self.position
                and _ground_release_confirmed(grounding, tick))

    def require_release_since(self, tick, *, unpredicted=False):
        if not self.ground_released_since(tick):
            self._motion.require_ground_release(tick, unpredicted=unpredicted)

    def accept_local_descent(self, receipt):
        if receipt.landed and receipt.supports(self.input_position):
            self._motion.predicted_descent = receipt
            self._motion.fall_velocity = None

    def accept_shelf_report(self, ground):
        # Only the active server correction may supersede the simulated swim.
        if ground is not self._reports.server_grounding or not ground[1] or ground[2] is not self.position:
            raise _StraightWalkUnsafe
        self._motion.rebase(self._positions, ground[2], ground[3])

    def accept_bank_flight(self, ground):
        """Continue the current jump from a fresh airborne bank correction."""
        jump = self._motion.jump
        if (ground is not self._reports.server_grounding or ground[1] or ground[2] is not self.input_position
                or jump.tick is None or ground[0] < jump.tick):
            raise _StraightWalkUnsafe
        self._motion.jump = replace(jump, velocity=ground[3][1])

    def replay_parkour(self, pose, level):
        x, y, z = pose.feet
        self._motion.rebase(self._positions, (x, y + 1.62, z), pose.velocity)
        self._motion.jump = replace(self._motion.jump, tick=pose.launch_tick, velocity=pose.rise,
                                    floor=level + 1.62 if pose.launch_tick is not None else None)

    def finish_landing(self):
        self._motion.pending_landing = None

    def stop_landing_drift(self):
        self._motion.reset_velocity()

    def reserve_tower_landing(self):
        self._motion.pending_landing = self._motion.landing_candidate
        return self._motion.pending_landing

    def owe_jump_release(self):
        self._motion.jump_was_pressed = True

    def restore_heading(self, rotation):
        self._rotation = rotation

    def steer_sprint(self, pressed):
        self._sprint_key = pressed

    def release_sprint_key(self, *, preserve=False):
        self._sprint_key = False
        self._sprint_release_pending = self._sprinting or (preserve and self._sprint_release_pending)

    def steer_sneak(self, pressed, *, release_generation=None):
        self._sneaking = pressed
        if release_generation is not None and self._reports.pose_generation == release_generation:
            self._sneak_release_pending = True

    async def _send_typed_input(self, packet, *, before_send):
        if self._input_owner is None:
            await self.packets.send(packet, _before_send=before_send)
        else:
            await self.packets.send(packet, _input_owner=self._input_owner, _at_link=before_send)

    async def _submit_auth(self, packet, receipt: InputReceipt, *, validate=None,
                           submission=None, displaced=False, pose=None):
        """Commit one input at link entry and publish completion only on return."""
        tick = packet.client_tick

        def handoff():
            if receipt.tick is not None or tick != self._tick:
                raise RuntimeError("stale or repeated input handoff")
            if validate is not None:
                validate()
            if self._input_owner is not None and self.packets._input_owner is not self._input_owner:
                raise PermissionError("input owner revoked before link handoff")
            # A correction can arrive while transport is suspended. A failed
            # transport consumes its tick, a rejected proposal consumes none.
            self._tick += 1
            receipt.mark(tick, pose or (self._reports.pose_generation, self._reports.teleport_pending),
                         displaced, submission)

        await self._send_typed_input(packet, before_send=handoff)
        if receipt.tick is None:
            raise RuntimeError("transport skipped input admission")
        receipt.complete(submission)

    async def _send_input(self, intent: FrameIntent) -> int:
        """Project and submit precisely one typed frame through the motion owner."""
        origin = await _capture(self, intent)
        if origin is None:
            return self._tick
        checked = getattr(self, "_route_guard", None) is not None or intent.hooks.validate_step is not None
        blocks = self._predicted_jump_blocks if checked else None
        terrain = None if blocks is None else blocks.terrain_proof()
        # The existing projection/step validators read the actual swept terrain.
        # Preserve precisely those dependencies until the transport owns input;
        # never treat an unrelated terrain revision as an invalid step.
        with nullcontext() if terrain is None else blocks._track_navigation_terrain(terrain):
            try:
                motion = _project(self, intent, origin)
            except UnsafeDescent:
                self._motion.predicted_descent = None
                raise _StraightWalkUnsafe from None
            pending = _reserve(self, intent, origin, motion)
        pending.handoff_terrain = None if terrain is None else (blocks, terrain)
        try:
            landing = await _transmit(self, intent, origin, motion, pending)
        except _IdleFallStale:
            if origin.respawn_fall is not None:
                self._idle_motion.abandon_respawn(origin.respawn_fall, origin.tick)
            return origin.tick
        return _commit(self, intent, origin, motion, pending, landing)


class FrameOrigin:
    __slots__ = (
        "jump",
        "boat",
        "correction_tick",
        "descent",
        "descent_correction",
        "fall_frame",
        "fall_velocity",
        "generation",
        "glide_press",
        "grounding",
        "held",
        "hold_position",
        "idle_contact",
        "jump_edge",
        "jump_pressed",
        "look",
        "move_vector",
        "neutral",
        "ordinary_fall_carry",
        "ordinary_step",
        "origin",
        "predict_grounded",
        "previous_rotation",
        "release_sprint",
        "respawn_fall",
        "rotation",
        "sneak_changed",
        "sneaking",
        "sprint_key",
        "teleport_pending",
        "tick",
        "tread_release",
        "y_rad",
    )


async def _capture(self, intent: FrameIntent):
    frame = FrameOrigin()
    frame.hold_position = intent.override.hold_position
    frame.jump_edge = intent.jump.jump_edge
    frame.jump_pressed = intent.jump.jump_pressed
    frame.move_vector = intent.steering.move_vector
    frame.ordinary_step = intent.override.ordinary_step
    frame.predict_grounded = intent.ground.predict_grounded
    frame.sneak_changed = intent.steering.sneak_changed
    self._require_input()
    release_before = self._motion.unconfirmed_ground_release_tick
    respawn_idle = (intent.manual.idle_fall and intent.manual.manual_input and intent.manual.control_update is None and frame.ordinary_step is None
                    and not (frame.hold_position or intent.steering.forward or intent.steering.backward or intent.steering.strafe or frame.jump_pressed or any(frame.move_vector or ()))
                    and not (intent.payload.item_use_transaction or intent.payload.block_actions or intent.manual.supplied or intent.air.flight or intent.manual.pose_action))
    if not respawn_idle and self._idle_motion.respawn is not None:
        self._idle_motion.abandon_respawn(self._idle_motion.respawn, self._tick)
    frame.respawn_fall = await self._idle_motion.prepare_respawn() if respawn_idle else None
    if respawn_idle and frame.respawn_fall is None and self._can_send_input:
        await self._idle_motion.request_corrected_fall_coverage()
    # A normal terrain write can coincide with a real dimension/respawn
    # event. Do not build an input from the old pose after such a yield.
    if intent.manual.idle_fall and not self._can_send_input:
        return None
    if frame.respawn_fall is not None:
        frame.ordinary_step = frame.respawn_fall.frames[0]
    elif respawn_idle and release_before is None and self._motion.unconfirmed_ground_release_tick is not None:
        frame.hold_position = True
    frame.sneaking, frame.sprint_key, frame.release_sprint = self._sneaking, self._sprint_key, self._sprint_release_pending
    frame.held = self._held_controls
    if intent.manual.control_update is not None:
        frame.sneaking = intent.manual.control_update.sneaking
        frame.sprint_key = intent.manual.control_update.sprint_key
        frame.release_sprint = intent.manual.control_update.release_sprint
        frame.held = intent.manual.control_update.held
        frame.sneak_changed = frame.sneaking != self._sneaking
    frame.sneak_changed |= self._sneak_release_pending and not frame.sneaking
    if intent.manual.manual_input or intent.manual.control_update is not None:
        frame.move_vector = self._manual_directions(intent.manual.control_update)
        if "jump" in frame.held:
            frame.jump_pressed = True
            frame.jump_edge = not self._motion.jump_was_pressed
    frame.origin = self._positions.input_origin
    frame.fall_frame = None
    frame.fall_velocity = None
    frame.tread_release = None
    frame.ordinary_fall_carry = False
    fall_motion = self._motion.velocity
    frame.idle_contact = self._idle_motion.contact_at(self._predicted_jump_blocks) if intent.manual.idle_fall else self._idle_motion.contact
    if intent.manual.idle_fall and frame.idle_contact is None and frame.respawn_fall is None:
        fall = self._idle_motion.step()
        if fall is not None:
            frame.tread_release = self._idle_motion.release
            frame.fall_velocity = self._motion.velocity[1]
            if fall is False:
                frame.hold_position = True
            else:
                frame.ordinary_step = fall
                frame.ordinary_fall_carry = (frame.tread_release.forward is None if frame.tread_release is not None
                                       else bool(fall_motion[0] or fall_motion[2]))
            blocks = self._predicted_jump_blocks
            frame.fall_frame = self._idle_motion.capture_frame(blocks, frame.origin, fall_motion)
    frame.tick = self._tick
    frame.generation = self._reports.pose_generation
    frame.correction_tick = self._reports.last_correction_tick
    frame.teleport_pending = self._reports.teleport_pending
    jump = frame.jump = self._motion.jump
    frame.grounding = self._reports.server_grounding
    frame.descent_correction = self._reports.jump_descent_correction
    landing_blocks = self._predicted_jump_blocks
    if (intent.manual.idle_fall and not frame.jump_pressed and not (intent.steering.forward or intent.steering.backward or intent.steering.strafe or any(frame.move_vector or ()))
            and jump.floor is not None and jump.surface is None and jump.tick is not None
            and (jump.velocity <= 0 or frame.descent_correction is not None)
            and jump.tick <= frame.correction_tick and frame.grounding is not None
            and frame.grounding[:2] == (frame.correction_tick, False) and frame.grounding[2] is frame.origin
            and math.isfinite(frame.grounding[3][1]) and landing_blocks is not None
            and self._standard_ground_motion(landing_blocks) and self._ordinary_prediction_pose() is not None):
        # Once a jump is descending, neutral frames can follow a corrected trajectory.
        frame.jump = replace(jump, velocity=frame.grounding[3][1])
        frame.descent_correction = frame.grounding
    frame.glide_press = intent.manual.pose_action == "START_GLIDING"
    frame.previous_rotation = self._rotation
    frame.look = self._look_submission
    frame.rotation = frame.previous_rotation
    if frame.look is not None:
        try:
            frame.rotation = frame.look.step(self._last_submitted_rotation or frame.previous_rotation)
        except ValueError as error:
            # End only the turn. Regular input continues at the current facing.
            self._look_submission = None
            frame.look.waiter.set_exception(error)
            frame.look = None
    pitch, yaw = frame.rotation
    frame.y_rad = math.radians(yaw)
    frame.boat = self._vehicles.active_boat()
    frame.descent = self._current_descent()
    frame.neutral = not (intent.steering.forward or intent.steering.backward or intent.steering.strafe or any(frame.move_vector or ()))
    if frame.descent is not None and (
        frame.boat is not None or intent.air.flight is not None or intent.air.flight_switch is not None or intent.air.flight_toggle
        or self._vehicles.controls_horse or intent.manual.supplied is not None or frame.jump_pressed or intent.manual.pose_action is not None
        or intent.manual.swim_change is not None or frame.sneaking or frame.sprint_key or frame.sneak_changed or intent.ground.walk_height is not None
        or intent.payload.block_actions or intent.payload.item_use_transaction is not None or intent.override.collision_motion is not None
        or frame.ordinary_step is not None or frame.hold_position
        or not (frame.neutral or intent.ground.descent_footing is frame.descent
                or (intent.jump.descent_blocks is frame.descent.blocks and frame.descent.position is None))
    ):
        self._motion.predicted_descent = frame.descent = None
    if intent.ground.descent_footing is not None and (frame.descent is not intent.ground.descent_footing or not frame.descent.landed):
        raise _StraightWalkUnsafe
    if frame.descent is not None and frame.descent.position is not None:
        if frame.move_vector is None:
            frame.move_vector = (0.0, 0.0)
        frame.predict_grounded |= frame.descent.landed
    return frame


class FrameProjection:
    __slots__ = (
        "jump",
        "backward",
        "descent",
        "descent_dx",
        "descent_dz",
        "descent_speed",
        "descent_terrain_revision",
        "direction",
        "dx",
        "dy",
        "dz",
        "forward",
        "jump_down",
        "keys",
        "movement",
        "next_pos",
        "next_velocity",
        "packet",
        "sprinting",
        "strafe",
    )


def _project(self, intent: FrameIntent, captured: FrameOrigin):
    frame = FrameProjection()
    frame.jump = captured.jump
    frame.backward = intent.steering.backward
    collision_motion = intent.override.collision_motion
    frame.descent = captured.descent
    frame.descent_dx = frame.descent_dz = 0.0
    frame.descent_speed = frame.descent_terrain_revision = None
    frame.forward = intent.steering.forward
    jump_edge = captured.jump_edge
    jump_pressed = captured.jump_pressed
    frame.strafe = intent.steering.strafe
    if not self._prediction_enabled:
        if (frame.forward or frame.backward or frame.strafe or any(captured.move_vector or ()) or jump_pressed
                or intent.air.flight is not None or intent.air.flight_switch is not None or captured.glide_press or intent.manual.swim_change is True
                or intent.manual.supplied is not None or captured.boat is not None or self._vehicles.controls_horse):
            self._require_prediction()
        if captured.origin is None:
            raise RuntimeError("player position is not synchronized")
        # The active input anchor can be newer than the last server report.
        frame.next_pos = captured.origin
        frame.dx = frame.dy = frame.dz = 0.0
        frame.next_velocity = (frame.dx, frame.dy, frame.dz)
        frame.direction, scale = 0, 1.0
        frame.sprinting, sprint_changed = False, self._sprinting
    elif intent.air.flight is not None:
        if captured.origin is None or captured.boat is not None:
            raise RuntimeError("flight requires a synchronized unmounted player")
        x, y, z = captured.origin
        frame.strafe, frame.direction = intent.air.flight.vector
        scale = 1.0
        frame.forward, frame.backward = frame.direction > 0.01, frame.direction < -0.01
        frame.sprinting, sprint_changed = False, self._sprinting
        jump_pressed = intent.air.flight.vertical > 0
        jump_edge = not self._motion.jump_was_pressed
        (frame.dx, frame.dy, frame.dz), frame.next_velocity = intent.air.flight.step(self._motion.velocity)
        frame.next_pos = (x + frame.dx, y + frame.dy, z + frame.dz)
    elif captured.boat is None:
        if captured.origin is None:
            raise RuntimeError("player position is not synchronized")
        prediction = predict_ground(
            GroundOrigin(
                captured.origin, self._motion.velocity, captured.y_rad, captured.tick,
                self._motion.fall_velocity, self._reports.observed_ground,
                self._movement_speed, self._sprinting,
            ),
            GroundDrive(
                vector=captured.move_vector,
                sneaking=captured.sneaking,
                sprint_key=captured.sprint_key,
                release_sprint=captured.release_sprint,
                jump_pressed=jump_pressed,
                glide_press=captured.glide_press,
                neutral=captured.neutral,
                predict_grounded=captured.predict_grounded,
                supplied_distance=intent.manual.supplied.distance if intent.manual.supplied is not None else None,
            ),
            steering=intent.steering,
            jump=captured.jump,
            launch=intent.jump,
            surface=intent.ground,
            descent=frame.descent,
            boost=self._manual_jump_boost if intent.manual.manual_input or intent.manual.control_update is not None else None,
        )
        if not prediction.descent_valid:
            frame.descent = None
        frame.next_pos, frame.next_velocity, (frame.dx, frame.dy, frame.dz) = prediction.position, prediction.velocity, prediction.delta
        frame.strafe, frame.direction, scale = prediction.strafe, prediction.direction, prediction.scale
        frame.forward, frame.backward = prediction.forward, prediction.backward
        frame.sprinting, sprint_changed = prediction.sprinting, prediction.sprint_changed
        frame.jump = prediction.jump
        frame.descent_speed, frame.descent_terrain_revision = prediction.descent_speed, prediction.descent_terrain_revision
        frame.descent_dx, frame.descent_dz = prediction.descent_dx, prediction.descent_dz
    else:
        if frame.forward or frame.backward or frame.strafe or jump_pressed or intent.manual.supplied is not None or intent.manual.pose_action is not None:
            raise RuntimeError("boat input owns movement")
        frame.strafe, frame.direction = self._vehicles.boat_directions
        scale = 1.0
        frame.forward = frame.direction > 0
        frame.sprinting, sprint_changed = False, self._sprinting
        # BDS simulates the paddles from movement input. Repeat the latest
        # authoritative boat pose and velocity independently of the camera.
        frame.next_pos = captured.boat.position
        frame.next_velocity = captured.boat.boat_velocity
        frame.dx, frame.dy, frame.dz = frame.next_velocity
    if captured.hold_position:
        # Input can be released without advancing a pose that needs a server correction.
        collision_motion = captured.origin, self._motion.velocity
        frame.jump = frame.jump.without_flight()
    elif captured.ordinary_step is not None:
        px, py, pz = captured.ordinary_step.feet_position
        collision_motion = (px, py + 1.62, pz), captured.ordinary_step.velocity
        if captured.ordinary_step.on_ground:
            frame.jump = frame.jump.without_flight()
    if (horse_directions := self._vehicles.horse_directions()) is not None:
        # The server drives the horse from the input vectors. Keep the ordinary player pose and delta.
        scale = 1.0
        frame.strafe, frame.direction = horse_directions
        frame.forward, frame.backward = frame.direction > 0, frame.direction < 0
    if collision_motion is not None:
        frame.next_pos, frame.next_velocity = collision_motion
        frame.dx, frame.dy, frame.dz = (b - a for a, b in zip(captured.origin, frame.next_pos))
    frame.jump_down = jump_pressed or captured.glide_press
    changes_sprint = sprint_changed or ((captured.release_sprint or intent.ground.request_sprint_stop) and not frame.sprinting)
    frame.keys = InputKeys(
        strafe=frame.strafe, forward_axis=frame.direction, scale=scale, forward=frame.forward, backward=frame.backward,
        analog=captured.move_vector is not None or intent.air.flight is not None,
        sneaking=captured.sneaking, sneak_changed=captured.sneak_changed, sprinting=frame.sprinting, sprint_key=captured.sprint_key,
        changes_sprint=changes_sprint, jump_down=frame.jump_down, jump_edge=jump_edge,
        starts_jump=(intent.air.flight is None and jump_pressed and frame.dy > 0 and frame.jump.floor is not None
                     and captured.origin[1] == frame.jump.floor),
        was_jumping=self._motion.jump_was_pressed, swim_change=intent.manual.swim_change, pose_action=intent.manual.pose_action,
        missed_swing=intent.manual.missed_swing, flight_switch=intent.air.flight_switch,
        flight_vertical=intent.air.flight.vertical if intent.air.flight is not None else 0,
        handled_teleport=captured.teleport_pending is not None, supplied=intent.manual.supplied is not None,
    )
    frame.packet, frame.movement = encode_player_input(
        self.packets.protocol.binding, tick=captured.tick, rotation=captured.rotation, next_pos=frame.next_pos,
        delta=frame.next_velocity if intent.air.flight is not None else (frame.dx, frame.dy, frame.dz), keys=frame.keys,
        item_use_transaction=intent.payload.item_use_transaction, block_actions=intent.payload.block_actions, boat=captured.boat,
    )
    return frame


class FrameReservation:
    __slots__ = (
        "blocks",
        "coast_terrain",
        "descent_candidate",
        "direction_guard",
        "route_guard",
        "handoff_terrain",
        "ground_release_pose",
        "ground_stop",
        "idle_coast",
        "stationary_contact",
        "jump_contact",
        "launch",
        "launch_candidate",
        "leaves_ground_release",
        "leaves_speed_stance",
        "moves",
        "position_sequence",
        "predicted_jump",
        "prediction_blocks",
        "prediction_pose",
        "speed_input",
        "speed_request",
        "track_tread_fall",
    )


def _reserve(self, intent: FrameIntent, captured: FrameOrigin, projected: FrameProjection):
    frame = FrameReservation()
    if projected.descent is None and captured.descent is not None:
        self._motion.predicted_descent = None
    frame.launch = None
    # No packet can be dispatched between this hook and entering send().
    if intent.hooks.before_send is not None:
        intent.hooks.before_send()
    if intent.hooks.validate_step is not None:
        intent.hooks.validate_step(captured.origin, projected.next_pos)
    frame.speed_request = self._navigation_ground_speed
    frame.moves = bool(projected.movement.x or projected.movement.y or projected.jump_down or projected.next_pos != captured.origin)
    frame.leaves_speed_stance = frame.speed_request is not None and frame.moves
    frame.position_sequence = self._positions.sequence

    if frame.leaves_speed_stance and not self._navigation_speed_walk_current(frame.speed_request):
        raise _NavigationGroundSpeedLost
    frame.blocks = self._predicted_jump_blocks
    stationary = captured.move_vector in (None, (0.0, 0.0)) and not (projected.forward or projected.backward or projected.strafe)
    frame.jump_contact = None
    if (intent.manual.idle_fall and stationary and projected.jump.reached_floor and frame.blocks is not None
            and captured.jump.tick is not None and captured.jump.tick <= captured.correction_tick < captured.tick
            and self._reports.observed_ground is False and captured.grounding is not None and captured.descent_correction is captured.grounding
            and captured.grounding[:2] == (captured.correction_tick, False) and captured.grounding[2] is self.position
            and captured.grounding[2][1] > projected.next_pos[1] + _POSE_TOLERANCE and math.isfinite(captured.grounding[3][1])
            and captured.jump.velocity < projected.dy - _POSE_TOLERANCE and self._standard_ground_motion(frame.blocks)):
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            terrain = frame.blocks.terrain_proof()
            with frame.blocks._track_navigation_terrain(terrain):
                if self._idle_motion.jump_landing_proven(frame.blocks, captured.origin, projected.next_pos, (projected.dx, captured.jump.velocity, projected.dz)):
                    frame.jump_contact = pose, frame.blocks.dimension_id, captured.grounding, terrain

    frame.idle_coast = intent.manual.idle_fall and captured.idle_contact is not None and projected.next_pos != captured.origin
    # A non-moving interaction can still advance the exact local input anchor.
    # Transfer only a current zero-motion witness, using actual support reads.
    frame.stationary_contact = (
        not intent.manual.idle_fall
        and captured.idle_contact is not None and captured.idle_contact.terrain is None
        and captured.idle_contact.blocks is frame.blocks
        and self._active_done is None and self._action_lock.locked()
        and captured.neutral and not frame.moves
        and projected.next_velocity == self._motion.velocity == (0., 0., 0.)
        and projected.next_pos == captured.origin and captured.idle_contact.position is captured.origin
        and captured.boat is None and captured.teleport_pending is None
        and not captured.sneak_changed
        and intent.manual.control_update is None and intent.manual.pose_action is None
        and intent.manual.swim_change is None and intent.manual.supplied is None
        and intent.air == FlightIntent() and intent.override == MotionOverride()
        and intent.ground == GroundConstraints()
        and not captured.hold_position and captured.ordinary_step is None
        and not captured.jump_pressed and not projected.sprinting
        and self._idle_motion.contact_proven(captured.idle_contact)
    )
    frame.coast_terrain = None
    if (frame.idle_coast or frame.stationary_contact) and projected.next_pos[1] == captured.origin[1]:
        coast_origin = captured.origin[0], captured.origin[1] - 1.62, captured.origin[2]
        coast_end = projected.next_pos[0], projected.next_pos[1] - 1.62, projected.next_pos[2]
        terrain = frame.blocks.terrain_proof()
        with frame.blocks._track_navigation_terrain(terrain):
            if frame.blocks.terrain.level_walk_clearance(coast_origin, coast_end) is True:
                frame.coast_terrain = terrain

    track_launch = (intent.jump.track_stationary_jump and bool(self._predicted_landing_observers) and frame.blocks is not None
                    and projected.jump.tick == captured.tick and not self._motion.jump_was_pressed and self._input_source is None
                    and stationary and self._motion.velocity == (0.0, 0.0, 0.0)
                    and self._standing_jump_pose() and self._reports.observed_ground is True
                    and captured.origin == self.position
                    and (projected.next_pos[0], projected.next_pos[2]) == (captured.origin[0], captured.origin[2]))
    frame.predicted_jump = self._motion.predicted_jump
    if frame.predicted_jump is not None:
        frame.launch = frame.predicted_jump.launch
        if (frame.predicted_jump.tick != captured.jump.tick or captured.boat is not None or intent.air.flight is not None or captured.glide_press
                or projected.jump.surface is not None or intent.ground.walk_height is not None or intent.manual.supplied is not None
                or not stationary or not self._standing_jump_pose()
                or (projected.next_pos[0], projected.next_pos[2]) != (frame.launch[0], frame.launch[2])
                or not frame.predicted_jump.terrain.current):
            self._discard_predicted_jump()
            frame.predicted_jump = None
        elif projected.next_pos[1] > frame.predicted_jump.swept_to[1]:
            frame.predicted_jump = self._motion.predicted_jump = _PredictedJump.prove(
                frame.blocks, frame.predicted_jump.tick, frame.launch, projected.next_pos,
            )
    frame.launch_candidate = None
    if track_launch:
        frame.launch_candidate = self._motion.predicted_jump = _PredictedJump.prove(
            frame.blocks, captured.tick, captured.origin, projected.next_pos,
        )
    frame.prediction_blocks = None
    frame.prediction_pose = None
    if (frame.blocks is not None and captured.boat is None and intent.air.flight is None and not intent.air.flight_toggle
            and intent.air.flight_switch is None and intent.manual.supplied is None and not captured.glide_press and captured.teleport_pending is None):
        frame.prediction_pose = self._ordinary_prediction_pose()
        if frame.prediction_pose is not None and _prediction_terrain_known(frame.blocks, captured.origin):
            frame.prediction_blocks = frame.blocks
    # An early correction can settle the candidate while the send is pending.
    self._motion.landing_candidate = (captured.tick, *intent.jump.landing_target) if intent.jump.landing_target is not None else None
    frame.descent_candidate = None
    if intent.jump.descent_blocks is not None and self._motion.landing_candidate is not None:
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            frame.descent_candidate = self._motion.predicted_descent = _PredictedDescent(
                self._motion.landing_candidate, (math.floor(captured.origin[0]), math.floor(captured.origin[2])),
                intent.jump.descent_blocks, intent.jump.descent_blocks.dimension_id, pose,
            )
    self._sending_rotation = captured.rotation
    stop_sprint = projected.keys.changes_sprint and not projected.keys.sprinting
    # The last server ground bit can predate a locally submitted takeoff.
    airborne_stop = stop_sprint and (
        self._reports.observed_ground is False or projected.jump.floor is not None or projected.jump.reached_floor
        or (captured.hold_position and captured.jump.tick is not None)
        or (captured.ordinary_step is not None and not captured.ordinary_step.on_ground)
    )
    # A delayed sprint boost can overtake takeoff after the sprint key
    # was already released. A neutral simulated frame can then attribute
    # a walk-speed reply, but cannot establish ground or a new stance.
    boost = self._observed_sprint_speed_at
    neutral_coast = (not stop_sprint and captured.ordinary_step is not None and not projected.sprinting
                     and self._active_done is not None and not self._sprint_key
                     and not (projected.movement.x or projected.movement.y or projected.jump_down)
                     and boost is not None and boost[1] == captured.generation)
    airborne_stop = airborne_stop or neutral_coast
    speed_pose = self._ground_speed_pose(airborne_stop=airborne_stop)
    frame.speed_input = None
    frame.ground_stop = None
    if speed_pose is not None and (stop_sprint or neutral_coast):
        moving = bool(projected.movement.x or projected.movement.y or projected.jump_down)
        frame.speed_input = (captured.tick, speed_pose, False, True, projected.next_pos, airborne_stop)
        if not moving and not airborne_stop and self._reports.observed_ground is True and captured.teleport_pending is None:
            world = (None if intent.ground.follow_stop_blocks is None else
                     (intent.ground.follow_stop_blocks, intent.ground.follow_stop_blocks.dimension_id, self._dimension_epoch))
            frame.ground_stop = frame.speed_input, self._positions.sequence, self._observed_sprint_speed_at, world
    elif (speed_pose is not None and captured.boat is None and intent.air.flight is None and not captured.sneaking and not projected.jump_down
          and projected.jump.floor is None and not self._vehicles.controls_horse and intent.manual.supplied is None
          and not captured.glide_press and intent.manual.swim_change is not True):
        moving = max(abs(projected.strafe), abs(projected.direction)) > 1e-12
        idle_release = not moving and speed_pose[0] is None
        if moving or idle_release or intent.hooks.validate_step is not None:
            # A checked approach can already be sending walk inputs with the boost released.
            checked_walk = not projected.sprinting and (idle_release or (intent.hooks.validate_step is not None
                            and (not moving or (boost is not None
                                 and self._ground_speed_pose_matches(boost[3], speed_pose)))))
            frame.speed_input = (captured.tick, speed_pose, moving, checked_walk, projected.next_pos, False)

    directional = bool(projected.movement.x or projected.movement.y or projected.jump_down or intent.manual.swim_change is True)
    frame.direction_guard = intent.hooks.before_direction_submit if directional else None
    frame.route_guard = getattr(self, "_route_guard", None) if directional else None
    frame.ground_release_pose = None
    if (intent.hooks.track_ground_release and stationary and not projected.jump_down and projected.jump.floor is None
            and captured.teleport_pending is None
            and (self._reports.observed_ground is True or (captured.predict_grounded and captured.idle_contact is not None
                                                   and self._idle_motion.contact_current(captured.idle_contact)))
            and (intent.hooks.validate_step is not None or projected.next_pos == captured.origin)
            and max(abs(projected.next_velocity[0]), abs(projected.next_velocity[2]))
            < (_ICE_REST_SPEED if intent.ground.ice_cruise else _REST_SPEED)):
        frame.ground_release_pose = self._ordinary_prediction_pose()
    frame.leaves_ground_release = self._motion.has_release_prediction and (
        not stationary or projected.jump_down or intent.air.flight is not None or intent.manual.swim_change is True or captured.boat is not None
    )
    frame.track_tread_fall = (intent.override.tread_fall or (captured.tread_release is not None and captured.ordinary_step is not None)
                        or captured.ordinary_fall_carry or captured.respawn_fall is not None)

    # A new movement or pose-changing frame can reach the transport
    # even if its await fails before local position/controls commit.
    # Retire the prior stop's read-only witness before that attempt;
    # ordinary stationary neutral inputs may still settle its velocity.
    if (frame.moves or intent.manual.control_update is not None or intent.manual.pose_action is not None
            or intent.manual.swim_change is not None or intent.air.flight is not None or intent.air.flight_switch is not None
            or intent.air.flight_toggle or intent.manual.supplied is not None or captured.boat is not None or self._vehicles.controls_horse):
        self._completed_stop_pose = None
    return frame


async def _transmit(self, intent: FrameIntent, captured: FrameOrigin, projected: FrameProjection, pending: FrameReservation):
    notify = intent.hooks.on_transport_send
    submission = notify if isinstance(notify, InputSubmission) else None
    receipt = submission.receipt if submission and submission.receipt is not None else InputReceipt()

    def validate() -> None:
        monitor = pending.route_guard
        if monitor is not None and (self._route_guard is not monitor or not monitor.check()):
            raise _WalkInterrupted(monitor.result())
        if pending.direction_guard is not None:
            pending.direction_guard()
        validate_evidence()
        check = submission.check if submission else notify
        if check is not None:
            check(captured.tick)
        if notify is not None:
            validate_evidence()
        if pending.leaves_ground_release:
            self._motion.retire_release_prediction()

    def validate_evidence() -> None:
        monitor = pending.route_guard
        if monitor is not None and self._route_guard is not monitor:
            raise _WalkInterrupted(monitor.result(reason="position_changed"))
        if monitor is not None or pending.handoff_terrain is not None:
            reason = None
            if (self._positions.input_origin is not captured.origin
                    or self._positions.sequence != pending.position_sequence
                    or self._reports.pose_generation != captured.generation
                    or self._reports.last_correction_tick != captured.correction_tick
                    or self._reports.teleport_pending != captured.teleport_pending):
                reason = "position_changed"
            elif pending.handoff_terrain is not None:
                blocks, terrain = pending.handoff_terrain
                if self._predicted_jump_blocks is not blocks or not terrain.current:
                    reason = "edge_unavailable"
            if reason is not None:
                if monitor is not None:
                    raise _WalkInterrupted(monitor.result(reason=reason))
                # A validated neutral has a physical trajectory, too. Its
                # owner can fall back to a legal hold without this stale move.
                raise _StraightWalkUnsafe
        if captured.ordinary_fall_carry and not self._idle_motion.frame_current(captured.fall_frame, strict_carry=True):
            raise _IdleFallStale
        if captured.respawn_fall is not None and not self._idle_motion.respawn_current(captured.respawn_fall):
            raise _IdleFallStale
        if pending.leaves_speed_stance and not self._navigation_speed_walk_current(pending.speed_request):
            raise _NavigationGroundSpeedLost
        if pending.leaves_speed_stance or (pending.direction_guard is not None and pending.moves):
            self._ground_speed_moved_sequence = pending.position_sequence

    # Count attempts even if the transport subsequently fails before the
    # handoff. Only an unchanged generation can prove no input was attempted.
    self._input_attempts += 1
    if pending.moves:
        self._motion_attempts += 1
    try:
        if pending.moves and not pending.leaves_speed_stance and pending.direction_guard is None:
            self._ground_speed_moved_sequence = pending.position_sequence
        await self._submit_auth(projected.packet, receipt, validate=validate, submission=submission,
                                pose=(captured.generation, captured.teleport_pending),
                                displaced=projected.next_pos != captured.origin)
        if intent.override.tread_fall:
            self._idle_motion.discard_release()
        # An asynchronous transport may suspend before enqueueing the frame.
        if pending.speed_input is not None and (self._ground_speed_input_current(pending.speed_input)
                or pending.ground_stop is not None and self._ground_speed_corrected_follow_stop(pending.ground_stop)):
            self._record_speed_input(pending.speed_input, projected.sprinting)
            if pending.ground_stop is not None:
                self._ground_stop_input = pending.ground_stop
        else:
            self._ground_sprint_span = None
        if pending.leaves_speed_stance and pending.speed_request is self._navigation_ground_speed:
            self._navigation_ground_speed = None
        if captured.generation == self._reports.pose_generation and self._reports.teleport_pending == captured.teleport_pending:
            self._last_submitted_rotation = captured.rotation
            if captured.look is not None:
                # A frame already in the transport can land after a wait ends.
                if self._rotation is captured.previous_rotation:
                    self._rotation = captured.rotation
                if captured.look is self._look_submission and captured.rotation == captured.look.target:
                    self._finish_look(captured.tick)
        landing = self._motion.landing_candidate
        return landing
    except _IdleFallStale:
        raise
    except (Exception, asyncio.CancelledError) as error:
        transport_started = receipt.tick is not None
        cancelled_before_transport = (isinstance(error, asyncio.CancelledError) and not transport_started
                                      and asyncio.current_task().cancelling())
        target_lost_before_transport = isinstance(error, (_FollowTargetLost, _RouteGoalMoved, _WalkInterrupted)) and not transport_started
        if captured.respawn_fall is not None:
            self._idle_motion.abandon_respawn(captured.respawn_fall, captured.tick, uncertain=transport_started)
        if pending.track_tread_fall and not (cancelled_before_transport or target_lost_before_transport):
            self._idle_motion.discard_release()
        route_motion = submission is not None and (
            pending.moves or projected.sprinting or projected.jump_down or intent.manual.swim_change is True
        )
        current = receipt.current(self._reports) and not self._changing_dimension
        if current and (pending.track_tread_fall or route_motion):
            self.require_release_since(captured.tick, unpredicted=True)
        if current and intent.hooks.track_controls:
            # A supplied transport can accept a packet and still be awaiting when interrupted.
            # Keep its release and grounding obligations without committing a predicted move.
            self._sprint_release_pending |= projected.sprinting
            self._motion.jump_was_pressed |= projected.jump_down
            if intent.jump.landing_target is not None:
                self._motion.pending_landing = self._motion.landing_candidate
        self._discard_predicted_jump()
        if self._motion.predicted_descent is pending.descent_candidate:
            self._motion.predicted_descent = None
        if pending.idle_coast:
            self._idle_motion.discard_contact(captured.idle_contact)
        raise
    finally:
        self._sending_rotation = None
        self._motion.landing_candidate = None


def _commit(self, intent: FrameIntent, captured: FrameOrigin, projected: FrameProjection, pending: FrameReservation, landing):
    if captured.generation != self._reports.pose_generation or self._changing_dimension:
        self._discard_predicted_jump()
        self._motion.predicted_descent = None
        return captured.tick
    if (pending.ground_release_pose is not None and not self._motion.has_release_prediction
            and self._motion.unconfirmed_ground_release_tick is None and self._reports.teleport_pending is None
            and pending.ground_release_pose == self._ordinary_prediction_pose()):
        # Keep the first checked neutral frame that predicted rest. A delayed
        # correction for it still matters after subsequent neutral frames.
        self._motion.record_ground_release(captured.tick, captured.generation)
        grounding = self._reports.server_grounding
        if grounding is not None and grounding[2] is self.position:
            self._observe_ground_release(grounding)
    if captured.respawn_fall is not None and not self._idle_motion.respawn_current(captured.respawn_fall):
        self._idle_motion.abandon_respawn(captured.respawn_fall, captured.tick, uncertain=True)
        return captured.tick
    if captured.fall_frame is not None:
        if captured.ordinary_fall_carry and not self._idle_motion.frame_current(captured.fall_frame, strict_carry=True):
            # A stale frame may have reached transport: do not publish its contact.
            if self._idle_motion.release is captured.fall_frame.release:
                self._idle_motion.discard_release(captured.fall_frame.release)
            if self._reports.pose_generation == captured.generation and self._idle_motion.same_observation(captured.fall_frame):
                self.defer_ground_release(captured.tick)
            return captured.tick
        if not self._idle_motion.validate_result(captured.fall_frame, captured.ordinary_step):
            return captured.tick
    if intent.manual.control_update is not None:
        # The transport accepted this frame. Publish its held keys before yielding.
        self._held_controls = captured.held
        self._manual_vector = intent.manual.control_update.vector
        self._sneaking = captured.sneaking
        self._sprint_key = captured.sprint_key
    if intent.air.flight_switch is True or intent.manual.swim_change is True:
        self._reports.discard_move_landing()
    origin_committed = False
    if captured.boat is None:
        origin_committed = self._motion.commit_input(
            self._positions, self._reports, captured.origin, projected.next_pos, projected.next_velocity,
            correction_tick=captured.correction_tick,
        )
    if captured.respawn_fall is not None:
        self._idle_motion.advance_respawn(captured.respawn_fall, projected.next_pos, projected.next_velocity)
    if captured.fall_frame is not None and captured.ordinary_step is not None and self._positions.input_origin is projected.next_pos:
        self._idle_motion.commit_frame(
            captured.fall_frame, captured.ordinary_step, projected.next_pos, projected.next_velocity,
            ordinary_carry=captured.ordinary_fall_carry, fall_velocity=captured.fall_velocity,
        )
    elif captured.idle_contact is not None:
        self._idle_motion.commit_coast(
            captured.idle_contact, origin=captured.origin, position=projected.next_pos, velocity=projected.next_velocity,
            idle_fall=intent.manual.idle_fall, idle_coast=pending.idle_coast, coast_terrain=pending.coast_terrain,
            stationary_commit=(pending.stationary_contact and origin_committed
                               and self._reports.last_correction_tick == captured.correction_tick
                               and self._reports.teleport_pending == captured.teleport_pending),
        )
    self._sprinting = projected.sprinting
    self._sneak_release_pending = False
    self._sprint_release_pending = False
    if self._motion.jump_was_pressed and not projected.jump_down:
        self._motion.jump_release_clock_tick = self._clock.tick
    self._motion.jump_was_pressed = projected.jump_down
    if self._reports.teleport_pending != captured.teleport_pending:
        self._discard_predicted_jump()
        return captured.tick
    self._reports.teleport_pending = None
    if landing is not None:
        self._motion.pending_landing = landing
    if pending.descent_candidate is not None and self._motion.predicted_descent is pending.descent_candidate and landing is None:
        self._motion.predicted_descent = None
    if (projected.descent is not None and projected.descent.position is captured.origin and self._motion.predicted_descent is projected.descent
            and self._positions.input_origin is projected.next_pos and self._reports.last_correction_tick == captured.correction_tick):
        if (self._ordinary_prediction_pose() == projected.descent.pose
                and projected.descent.blocks.dimension_id == projected.descent.dimension
                and (projected.descent_terrain_revision == projected.descent.blocks._navigation_revision
                     or projected.descent.supports(captured.origin, dx=projected.descent_dx, dz=projected.descent_dz))):
            projected.descent.position = projected.next_pos
            if projected.descent_speed is not None:
                projected.descent.fall_speed = projected.descent_speed
                if projected.descent.landed and self._motion.pending_landing is projected.descent.landing:
                    self._motion.pending_landing = None
                    self._motion.fall_velocity = None
        else:
            self._motion.predicted_descent = None
    if captured.boat is not None or intent.air.flight is not None or self._motion.jump.tick != captured.jump.tick:
        self._discard_predicted_jump()
        return captured.tick
    if projected.jump.tick == captured.tick and self._reports.server_grounding is not None and self._reports.server_grounding[:2] == (captured.tick, True):
        # A correction can settle a new jump before it is committed.
        self._motion.jump = replace(self._motion.jump, sprint_extra=(0.0, 0.0))
    else:
        # Landing is a one-frame event, never part of the next launch.
        self._motion.jump = replace(projected.jump, reached_floor=False) if projected.jump.reached_floor else projected.jump
        if projected.jump.floor is None or projected.jump.tick != captured.jump.tick:
            self._reports.jump_descent_correction = None
        elif (captured.descent_correction is not None and captured.descent_correction is self._reports.server_grounding
                and self._positions.input_origin is projected.next_pos and self._positions.sequence == pending.position_sequence
                and pending.prediction_pose is not None and self._ordinary_prediction_pose() == pending.prediction_pose):
            self._reports.jump_descent_correction = captured.descent_correction
    if pending.jump_contact is not None:
        pose, dimension, grounding, terrain = pending.jump_contact
        if (self._positions.sequence == pending.position_sequence and self._reports.server_grounding is grounding
                and self._positions.input_origin is projected.next_pos and pending.blocks.dimension_id == dimension
                and self._ordinary_prediction_pose() == pose and terrain.current):
            self._idle_motion.commit_landing_contact(
                pending.blocks, projected.next_pos, pose, grounding=grounding, terrain=terrain, generation=captured.generation,
            )
    if pending.launch_candidate is not None and self._motion.predicted_jump is pending.launch_candidate:
        if (self._positions.input_origin is not projected.next_pos or self._motion.jump.tick != captured.tick
                or not self._standing_jump_pose() or not pending.launch_candidate.terrain.current):
            self._discard_predicted_jump()
    if pending.predicted_jump is not None and self._motion.predicted_jump is pending.predicted_jump:
        if self._positions.input_origin is not projected.next_pos or not self._standing_jump_pose():
            self._discard_predicted_jump()
        elif projected.jump.reached_floor:
            self._discard_predicted_jump()
            if pending.predicted_jump.terrain.current:
                x, y, z = projected.next_pos
                self._publish_predicted_landing(PredictedLanding(pending.predicted_jump.tick, captured.tick, (x, y - 1.62, z)))
    if (self._prediction_observers and pending.prediction_blocks is not None and self._positions.input_origin is projected.next_pos
            and self._reports.last_correction_tick == captured.correction_tick and pending.prediction_pose == self._ordinary_prediction_pose()
            and _prediction_terrain_known(pending.prediction_blocks, captured.origin)
            and (captured.origin == projected.next_pos or _prediction_terrain_known(pending.prediction_blocks, projected.next_pos))):
        PacketConnection._notify(self._prediction_observers.values(), PredictionStep(captured.tick, projected.next_pos))
    return captured.tick
