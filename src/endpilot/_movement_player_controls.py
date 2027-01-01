"""Player Controls within one Movement input owner."""

import asyncio
import math
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from ._navigation_attempt import NavigationBudget
from typing import Literal

from ._movement_intent import ControlIntent, FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks
from ._movement_flight import FlightResult
from ._route_motion import (
    _ICE_ACCELERATION,
    _ICE_RETENTION,
)
from .expression import animation
from .navigation import (
    Point,
)
from .player_state import PlayerState
from .simulation import (
    _GROUND_ACCELERATION,
    _ice_braking_speed,
    _GROUND_FRICTION,
    _SNEAK_SCALE,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
)


from ._movement_types import (
    _ManualControlUpdate, _Control, _DIRECTION_CONTROLS, _CONTROLS
)


class ManualControls:
    async def wait_for_input_end(self) -> None:
        """Wait for ticker shutdown and propagate failures without taking ownership of the task."""
        ticker = self._ticker
        if ticker is None:
            raise RuntimeError("movement has not started")
        await asyncio.wait((ticker,))
        if not ticker.cancelled():
            ticker.result()

    def _check_pose_control(self) -> None:
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._input_source is not None:
            raise RuntimeError("the scheduled input source owns movement")

    async def set_gliding(self, gliding: bool, usable_elytra: Callable[[], bool]) -> int | None:
        # A glide start can wait for a fall without holding the input lock.
        starting = int(bool(gliding))
        self._pending_glide_starts += starting
        try:
            return await self._set_gliding(gliding, usable_elytra)
        finally:
            self._pending_glide_starts -= starting

    async def _set_gliding(self, gliding: bool, usable_elytra: Callable[[], bool]) -> int | None:
        b = self.packets.protocol.binding
        flag = b.ActorFlags.GLIDING
        generation = self._reports.pose_generation
        self._check_pose_control()
        if gliding:
            self._require_prediction()
        if gliding and self._motion.fall_velocity is None:
            async with self._action_lock:
                self._check_pose_control()
                if (generation != self._reports.pose_generation or self._respawn_pending or self._changing_dimension
                        or not self._want_pose_change(flag, True)
                        or not usable_elytra() or self._incompatible_pose()):
                    return None
        if gliding and self._motion.fall_velocity is None:
            interruptions = (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.RespawnPacket.ID)
            try:
                await self.packets.wait_for_packet(
                    (b.require_packet("CorrectPlayerMovePredictionPacket").ID, *interruptions), timeout=1,
                    match=lambda _: generation != self._reports.pose_generation or self._motion.fall_velocity is not None,
                )
            except TimeoutError:
                return None
        async with self._action_lock:
            self._check_pose_control()
            if gliding:
                self._require_prediction()
            if (generation != self._reports.pose_generation or not self._can_send_input
                    or not self._ray_pose_current or self._vehicles.controls_boat
                    or not self._want_pose_change(flag, gliding)):
                return None
            if gliding:
                if (self._motion.fall_velocity is None or self._reports.observed_ground is not False or self._motion.jump_was_pressed
                        or not usable_elytra() or self._incompatible_pose()):
                    return None
            return await self._send_pose(flag, gliding, generation)

    async def set_crawling(self, crawling: bool, blocks) -> int | None:
        flag = self.packets.protocol.binding.ActorFlags.CRAWLING
        generation = self._reports.pose_generation
        async with self._action_lock:
            self._check_pose_control()
            if crawling:
                self._require_prediction()
            if (generation != self._reports.pose_generation or not self._can_send_input
                    or not self._ray_pose_current or self._vehicles.controls_boat
                    or not self._want_pose_change(flag, crawling) or self._incompatible_pose()):
                return None
            x, y, z = self._positions.input_origin
            x, y, z = math.floor(x), math.floor(y - 1.62 + 0.001), math.floor(z)
            head = (x, y + 1, z)
            suitable_headroom = blocks._has_full_collision(head) if crawling else blocks.terrain.stance_clearance(head) is True
            if (self._reports.observed_ground is not True or blocks._stance_support((x, y - 1, z)) is not True
                    or blocks.terrain.stance_clearance((x, y, z)) is not True or not suitable_headroom):
                return None
            return await self._send_pose(flag, crawling, generation)

    async def set_sneaking(self, sneaking: bool) -> int:
        """Submit a held sneak/stand state; return the submitted client tick.

        This does not imply that BDS accepted the state. Subsequent input
        frames keep the same held state until another call changes it.
        """
        return await self._set_held_pose("sneak", sneaking)

    async def set_sprinting(self, sprinting: bool) -> int:
        """Hold or release sprint input for subsequent forward-moving frames.

        Sprinting begins only with forward movement and ends when movement stops
        or sneaking starts. Return the submitted tick, not BDS acceptance.
        """
        return await self._set_held_pose("sprint", sprinting)

    async def _set_held_pose(self, control: Literal["sneak", "sprint"], pressed: bool) -> int:
        async with self._action_lock:
            if pressed:
                self._require_prediction()
            await self._ensure_input_origin()
            return await self._submit_control_state(control, pressed)

    def _clear_swimming(self) -> None:
        self._swim_epoch += 1
        self._swim_submitted = None
        self._swimming = None
        self._swim_metadata_tick = 0
        self.route_signals.water_swim_tick = None

    async def set_swimming(
        self, swimming: bool, *, water_contact: Callable[[tuple[float, float, float]], bool | None],
        mounted: Callable[[], bool],
    ) -> int | None:
        epoch = self._swim_epoch
        async with self._action_lock:
            if swimming:
                self._require_prediction()
            if self._closing:
                raise ConnectionError("movement is closed")
            if self._positions.input_origin is None and not self._respawn_pending:
                await self.wait_for_position_sync()
            if epoch != self._swim_epoch:
                raise RuntimeError("player position changed before submitting swim input")
            if self._respawn_pending:
                return None
            if self._input_source is not None or mounted():
                raise RuntimeError("another input source owns movement")
            if self._swim_submitted is None:
                if bool(self._swimming) == swimming:
                    return None
            else:
                tick, submitted = self._swim_submitted
                # An older or untimed flag can still be observed independently.
                if submitted == swimming and (self._swim_metadata_tick < tick or self._swimming == swimming):
                    return None
            if swimming:
                if (not self._ray_pose_current or not all(map(math.isfinite, self._positions.input_origin))
                        or water_contact(self._positions.input_origin) is not True):
                    return None

            return await self._submit_swim(swimming, manual_input=True)

    async def _submit_swim(self, swimming, directions=None, *, manual_input=False, constrain_horizontal=None,
                           before_send=None, before_direction_submit=None, on_transport_send=None):
        epoch = self._swim_epoch
        tick = await self._send_input(FrameIntent(
                         manual=ControlIntent(swim_change=swimming, manual_input=manual_input),
                         steering=Steering(move_vector=directions),
                         ground=GroundConstraints(constrain_horizontal=constrain_horizontal),
                         hooks=SubmissionChecks(before_send=before_send, before_direction_submit=before_direction_submit, on_transport_send=on_transport_send),
                     ))
        if epoch == self._swim_epoch:
            self._swim_submitted = (tick, swimming)
        return tick

    def _manual_directions(self, control_update: _ManualControlUpdate | None = None) -> tuple[float, float] | None:
        vector = self._manual_vector if control_update is None else control_update.vector
        target = self._move_target
        if target is None:
            return vector
        x, y, z = self._positions.input_origin
        dx, dz = target[0] - x, target[2] - z
        if (self._reports.observed_ground is False or abs(y - 1.62 - target[1]) > 0.05
                or (math.hypot(dx, dz) < 0.01
                    and all(abs(value) < _REST_SPEED for value in self._motion.velocity))):
            self._move_target = None
            return vector
        sneaking = self._sneaking if control_update is None else control_update.sneaking
        return self._ground_target_directions(dx, dz, math.radians(self._rotation[1]), sneaking=sneaking) or vector

    def _ground_target_directions(
        self, dx: float, dz: float, yaw: float, *, sneaking: bool | None = None, ice_cruise: bool = False,
        brake: Literal["active", "corridor"] | None = None,
    ) -> tuple[float, float] | None:
        if sneaking is None:
            sneaking = self._sneaking
        scale = _SNEAK_SCALE if sneaking else 1.0
        acceleration = _ICE_ACCELERATION if ice_cruise else self._movement_speed * _GROUND_ACCELERATION * scale
        retention = _ICE_RETENTION if ice_cruise else _GROUND_FRICTION
        if acceleration <= 0:
            return None
        # Steer for the total remaining ground travel, including the coasting
        # distance of the velocity carried into this input.
        factor = 1 - retention
        if ice_cruise and brake and (distance := math.hypot(dx, dz)):
            speed = _ice_braking_speed(distance)
            if brake == "corridor":
                # Allow a neutral coast only as far as the body's clearance
                # beyond the target centre. The sweep checks the actual input.
                margin = .5 - _PLAYER_HALF_WIDTH
                speed = min(speed, (distance + margin) * (1 - retention) - _REST_SPEED)
            factor = speed / distance
        ax = (dx * factor - self._motion.velocity[0]) / acceleration
        az = (dz * factor - self._motion.velocity[2]) / acceleration
        cap = max(1.0, math.hypot(ax, az))
        return ((ax * math.cos(yaw) + az * math.sin(yaw)) / cap,
                (-ax * math.sin(yaw) + az * math.cos(yaw)) / cap)

    def _clear_manual_input(self) -> None:
        self._manual_vector = None
        self._move_target = None
        self._held_controls.difference_update(_DIRECTION_CONTROLS)
        self._held_controls.discard("jump")

    @property
    def manual_move_vector(self) -> tuple[float, float] | None:
        return self._manual_vector

    def get_control_state(self, control: _Control) -> bool:
        if control not in _CONTROLS:
            raise ValueError(f"unknown control: {control!r}")
        return control in self._held_controls

    def _set_held_control(self, control: _Control, pressed: bool) -> None:
        if pressed:
            self._held_controls.add(control)
        else:
            self._held_controls.discard(control)

    async def set_control_state(self, control: _Control, pressed: bool) -> None:
        if control not in _CONTROLS:
            raise ValueError(f"unknown control: {control!r}")
        if not isinstance(pressed, bool):
            raise TypeError("pressed must be boolean")
        async with self._action_lock:
            self._check_pose_control()
            self._require_ground_input()
            if self.get_control_state(control) == pressed:
                return
            if pressed:
                self._require_prediction()
            if control in _DIRECTION_CONTROLS:
                keys = self._held_controls
                self._set_held_control(control, pressed)
                self._move_target = None
                self._manual_vector = (
                    float(("left" in keys) - ("right" in keys)),
                    float(("forward" in keys) - ("back" in keys)),
                )
                return

            await self._ensure_input_origin()
            self._require_ground_input()
            await self._submit_control_state(control, pressed)

    async def _submit_control_state(self, control: _Control, pressed: bool) -> int:
        held = self._held_controls.copy()
        if pressed:
            held.add(control)
        else:
            held.discard(control)
        return await self._send_input(FrameIntent(manual=ControlIntent(
                control_update=_ManualControlUpdate(
                    held, self._manual_vector, sneaking=pressed if control == 'sneak' else self._sneaking,
                    sprint_key=pressed if control == 'sprint' else self._sprint_key,
                    release_sprint=self._sprint_release_pending
                ),
            )))

    async def clear_control_states(self) -> None:
        async with self._action_lock:
            self._check_pose_control()
            self._require_ground_input()
            if self._held_controls - _DIRECTION_CONTROLS and self._positions.input_origin is None:
                await self.wait_for_position_sync()
            held = self._held_controls
            vector = (0.0, 0.0) if self._manual_vector is not None else None
            if not held - _DIRECTION_CONTROLS:
                self._manual_vector = vector
                held.clear()
                return

            self._require_ground_input()
            await self._send_input(FrameIntent(manual=ControlIntent(
                    control_update=_ManualControlUpdate(
                        set(), vector, sneaking=self._sneaking and 'sneak' not in held,
                        sprint_key=self._sprint_key and 'sprint' not in held, release_sprint=self._sprinting
                        if 'sprint' in held else self._sprint_release_pending
                    ),
                )))

    async def set_move_vector(self, strafe: float, forward: float) -> None:
        """Hold a local direction on scheduled frames, with positive left and forward."""
        if not all(math.isfinite(value) and abs(value) <= 1 for value in (strafe, forward)):
            raise ValueError("strafe and forward must be finite and between -1 and 1")
        async with self._action_lock:
            self._check_pose_control()
            self._require_ground_input()
            if strafe or forward:
                self._require_prediction()
            self._move_target = None
            self._held_controls.difference_update(_DIRECTION_CONTROLS)
            self._manual_vector = (float(strafe), float(forward))

    async def set_boat_input(self, *, forward: bool, turn: Literal["left", "right"] | None) -> None:
        if not isinstance(forward, bool):
            raise TypeError("boat forward input must be boolean")
        if turn not in (None, "left", "right"):
            raise ValueError("boat turn must be left, right, or None")
        async with self._action_lock:
            self._check_pose_control()
            self._require_prediction()
            boat = self._vehicles.observed_driver_boat()
            if boat is None:
                raise RuntimeError("boat input requires an observed driver seat")
            directions = (1.0 if turn == "left" else -1.0 if turn == "right" else 0.0, float(forward))
            if self._vehicles.active_boat() is None:
                self._clear_manual_input()
                self._motion.reset_velocity()
                self._finish_jump()
                self._motion.pending_landing = None
                self._reports.last_correction_tick = self._tick - 1
                self._vehicles.begin_boat(boat, directions, self._tick - 1)
            else:
                self._vehicles.set_boat_directions(directions)

    async def set_horse_input(
        self, direction: Literal["forward", "backward"] | None, *, strafe: Literal["left", "right"] | None,
    ) -> None:
        if direction not in (None, "forward", "backward"):
            raise ValueError("horse direction must be forward, backward, or None")
        if strafe not in (None, "left", "right"):
            raise ValueError("horse strafe must be left, right, or None")
        async with self._action_lock:
            self._require_input()
            if self._input_source is not None:
                raise RuntimeError("the scheduled input source owns movement")
            horse = self._vehicles.observed_driver_horse() if self.packets.protocol.number == 2225 else None
            if horse is None:
                self._vehicles.clear_horse()
                raise RuntimeError(
                    "horse input requires the observed driver seat of a saddled adult horse, donkey, or mule"
                )
            if direction is None and strafe is None:
                self._vehicles.clear_horse()
                return
            self._require_prediction()
            directions = (1 if strafe == "left" else -1 if strafe == "right" else 0,
                          1 if direction == "forward" else -1 if direction == "backward" else 0)
            if self._vehicles.horse_directions() is not None:
                self._vehicles.set_horse_directions(directions)
                return
            self._clear_manual_input()
            self._vehicles.begin_horse(horse, directions)

    async def move_to(self, position: tuple[float, float, float]) -> None:
        """Set a same-level feet target for the scheduled ordinary movement."""
        async with self._action_lock:
            target = await self._prepare_target(position)
            self._held_controls.difference_update(_DIRECTION_CONTROLS)
            self._manual_vector = (0.0, 0.0)
            self._move_target = target

    async def _prepare_target(self, position: Point) -> Point:
        target = tuple(map(float, position))
        if len(target) != 3 or not all(map(math.isfinite, target)):
            raise ValueError("move_to requires three finite coordinates")
        self._check_pose_control()
        self._require_ground_input()
        self._require_prediction()
        await self._ensure_input_origin()
        x, y, z = self._positions.input_origin
        feet_y = y - 1.62
        if self._reports.observed_ground is False or abs(feet_y - target[1]) > 0.05:
            raise ValueError(
                f"move_to requires a target on the current ground level "
                f"(feet Y={feet_y}, target Y={target[1]}, on_ground={self._reports.observed_ground})"
            )
        if target != self._move_target:
            dx, dz = target[0] - x, target[2] - z
            if dx or dz:
                self._set_facing(self._rotation[0], math.degrees(math.atan2(-dx, dz)))
        return target

    async def move_to_and_wait(self, position: Point, *, tolerance: float, timeout: float,
                               arrival: Literal["predicted", "server"]) -> Point:
        if arrival not in ("predicted", "server"):
            raise ValueError("arrival must be predicted or server")
        if not 0 < timeout < math.inf or not 0 <= tolerance < math.inf:
            raise ValueError("timeout must be positive and tolerance nonnegative, both finite")
        epoch = self._dimension_epoch

        def check_session():
            self._require_input()
            if epoch != self._dimension_epoch or self._stop_requested:
                raise RuntimeError("move_to_and_wait interrupted")

        def arrived():
            feet = self._input_feet()
            if feet is None or self._reports.observed_ground is False or abs(feet[1] - target[1]) > .05:
                raise RuntimeError("move_to_and_wait lost the target ground level")
            if self._movement_pending(navigation_owned=True) or math.dist(feet, target) > tolerance:
                return None
            if arrival == "predicted":
                return feet
            report = self.position_observation
            if report is not None and report.sequence > baseline:
                x, y, z = report.position
                reported = (x, y - 1.62, z)
                if math.dist(reported, target) <= tolerance:
                    return reported
            return None

        async def frame(index):
            check_session()
            if arrived() is not None:
                return None
            x, _, z = self._input_feet()
            vector = self._ground_target_directions(target[0] - x, target[2] - z,
                                                    math.radians(self._rotation[1]))
            return FrameIntent(steering=Steering(move_vector=vector))

        async with asyncio.timeout(timeout), self._action_lock:
            self._require_input()
            target = await self._prepare_target(position)
            baseline = self._positions.sequence
            with self._ground_motion():
                check_session()
                budget = NavigationBudget.start(math.ceil(timeout * 20) + 1, timeout)
                await self._ground_inputs(budget, frame, bound=True)
                check_session()
                if budget.input_phase != "idle":
                    raise RuntimeError("move_to_and_wait release unconfirmed")
                if (feet := arrived()) is None:
                    raise RuntimeError("move_to_and_wait lost arrival during release")
                return feet

    async def jump(self) -> int:
        """Submit a one-tick jump press and predicted vertical motion.

        Return the submitted tick, not proof of BDS displacement. The idle
        input stream continues the trajectory and releases the press.
        """
        async with self._action_lock:
            self._require_ground_input()
            self._require_prediction()
            await self._ensure_input_origin()
            return await self._send_input(FrameIntent(jump=JumpIntent(jump_pressed=True, track_stationary_jump=True), manual=ControlIntent(manual_input=True)))

    async def set_flying(self, flying: bool, state: PlayerState, *, require_permission: bool = True) -> None:
        """Submit a flight switch; the server determines whether it takes effect."""
        await self._flight.set_flying(flying, state, require_permission=require_permission)

    async def fly_to(self, blocks, state: PlayerState, feet_position, *,
                     horizontal_tolerance: float, vertical_tolerance: float, ticks: int) -> FlightResult:
        return await self._flight.fly_to(
            blocks, state, feet_position, horizontal_tolerance=horizontal_tolerance,
            vertical_tolerance=vertical_tolerance, ticks=ticks,
        )

    def _replay_flight_origin(self, origin: Point, velocity: Point) -> None:
        # Replaying acknowledged inputs does not create a server observation.
        self._motion.rebase(self._positions, origin, velocity, replay=True)

    async def missed_swing(self) -> int:
        """Left-click air: send the attack swing, then one MISSED_SWING input frame.

        Return the submitted client tick, not server acceptance.
        """
        async with self._action_lock:
            await self._ensure_input_origin()
            b = self.packets.protocol.binding
            await self.packets.send(animation(b, self.player_id, "SWING", source="ATTACK"))
            return await self._send_input(FrameIntent(manual=ControlIntent(missed_swing=True, manual_input=True)))

    def _request_motion_stop(self, done):
        if done is None or self._active_done is not done:
            return
        self._stop_requested = True
        self._explicit_stop_owner = (done, self._dimension_epoch, self._reports.pose_generation)
        if self.route_signals.parkour_control is not None and not self.route_signals.parkour_control.expired():
            self.route_signals.parkour_control.reschedule(asyncio.get_running_loop().time())
        if self._navigation_pose is not None:
            self._navigation_pose.cancel()
        self.route_signals.cancel_edit()
        self.route_signals.notify()

    async def stop_moving(self) -> None:
        """Release held directions and wait for an active action's release frames."""
        self._vehicles.clear_horse()
        self._vehicles.neutralize_boat()
        done = self._active_done
        if done is not None:
            self._request_motion_stop(done)
            await done.wait()
        elif self._manual_vector is not None:
            async with self._action_lock:
                if self._manual_vector is not None:
                    self._move_target = None
                    self._held_controls.difference_update(_DIRECTION_CONTROLS)
                    self._manual_vector = (0.0, 0.0)

    async def walk_forward(self, ticks: int = 24) -> int:
        """Submit forward input at 20 Hz, then release it. Return submitted moving frames."""
        return await self._walk(ticks, forward=True)

    async def walk_backward(self, ticks: int = 24) -> int:
        """Submit backward input at 20 Hz without turning; return submitted frames."""
        return await self._walk(ticks, backward=True)

    async def strafe_left(self, ticks: int = 24) -> int:
        """Submit leftward input without turning; return submitted frames."""
        return await self._walk(ticks, strafe=1)

    async def strafe_right(self, ticks: int = 24) -> int:
        """Submit rightward input without turning; return submitted frames."""
        return await self._walk(ticks, strafe=-1)

    async def walk_forward_left(self, ticks: int = 24) -> int:
        """Submit simultaneous forward/left input; return submitted frames."""
        return await self._walk(ticks, forward=True, strafe=1)

    async def walk_forward_right(self, ticks: int = 24) -> int:
        """Submit simultaneous forward/right input; return submitted frames."""
        return await self._walk(ticks, forward=True, strafe=-1)

    async def walk_backward_left(self, ticks: int = 24) -> int:
        """Submit simultaneous backward/left input; return submitted frames."""
        return await self._walk(ticks, backward=True, strafe=1)

    async def walk_backward_right(self, ticks: int = 24) -> int:
        """Submit simultaneous backward/right input; return submitted frames."""
        return await self._walk(ticks, backward=True, strafe=-1)

    async def jump_forward(self, ticks: int = 24) -> int:
        """Jump once while walking forward, then release forward input."""
        return await self._walk(ticks, forward=True, jump_first=True)

    async def sprint_jump_forward(self, runup_ticks: int = 8, ticks: int = 24) -> int:
        """Sprint forward for a run-up, jump, and keep carrying forward.

        One input window keeps the sprint key and forward momentum across the
        launch. Position the start so the takeoff frame lands where needed.
        Return submitted moving frames, not a server-observed landing.
        """
        if not isinstance(runup_ticks, int) or isinstance(runup_ticks, bool) or runup_ticks < 0:
            raise ValueError("runup_ticks must be a nonnegative integer")
        if not isinstance(ticks, int) or isinstance(ticks, bool) or ticks <= runup_ticks:
            raise ValueError("ticks must be an integer greater than runup_ticks")
        await self.set_sprinting(True)
        try:
            return await self._walk(ticks, forward=True, jump_at=runup_ticks)
        finally:
            await self.set_sprinting(False)

    async def hop_forward(self, ticks: int = 32) -> int:
        """Keep walking forward and jump again whenever the predicted player lands.

        Suitable for a prepared level floor; return submitted moving frames,
        not a server-observed landing or number of accepted jumps.
        """
        return await self._walk(ticks, forward=True, repeat_jump=True)

    async def hop_backward(self, ticks: int = 32) -> int:
        """Keep moving backward and jump again after predicted landings.

        Suitable for level ground; return submitted moving frames, not
        server-confirmed jumps or displacement.
        """
        return await self._walk(ticks, backward=True, repeat_jump=True)

    async def hop_left(self, ticks: int = 32) -> int:
        """Keep strafing left and repeat jumps after predicted landings.

        Suitable for prepared level ground; return submitted moving frames.
        """
        return await self._walk(ticks, strafe=1, repeat_jump=True)

    async def hop_right(self, ticks: int = 32) -> int:
        """Keep strafing right and repeat jumps after predicted landings.

        Suitable for prepared level ground; return submitted moving frames.
        """
        return await self._walk(ticks, strafe=-1, repeat_jump=True)

    async def hop_forward_left(self, ticks: int = 32) -> int:
        """Repeat forward-left jumps after predicted landings on level ground."""
        return await self._walk(ticks, forward=True, strafe=1, repeat_jump=True)

    async def hop_forward_right(self, ticks: int = 32) -> int:
        """Repeat forward-right jumps after predicted landings on level ground."""
        return await self._walk(ticks, forward=True, strafe=-1, repeat_jump=True)

    async def hop_backward_left(self, ticks: int = 32) -> int:
        """Repeat backward-left jumps after predicted landings on level ground."""
        return await self._walk(ticks, backward=True, strafe=1, repeat_jump=True)

    async def hop_backward_right(self, ticks: int = 32) -> int:
        """Repeat backward-right jumps after predicted landings on level ground."""
        return await self._walk(ticks, backward=True, strafe=-1, repeat_jump=True)

    async def jump_backward(self, ticks: int = 24) -> int:
        """Jump once while walking backward, then release backward input."""
        return await self._walk(ticks, backward=True, jump_first=True)

    async def jump_forward_left(self, ticks: int = 24) -> int:
        """Jump once with forward/left input; return submitted moving frames."""
        return await self._walk(ticks, forward=True, strafe=1, jump_first=True)

    async def jump_forward_right(self, ticks: int = 24) -> int:
        """Jump once with forward/right input; return submitted moving frames."""
        return await self._walk(ticks, forward=True, strafe=-1, jump_first=True)

    async def jump_backward_left(self, ticks: int = 24) -> int:
        """Jump once with backward/left input; return submitted moving frames."""
        return await self._walk(ticks, backward=True, strafe=1, jump_first=True)

    async def jump_backward_right(self, ticks: int = 24) -> int:
        """Jump once with backward/right input; return submitted moving frames."""
        return await self._walk(ticks, backward=True, strafe=-1, jump_first=True)

    async def jump_left(self, ticks: int = 24) -> int:
        """Jump once while strafing left, then release lateral input."""
        return await self._walk(ticks, strafe=1, jump_first=True)

    async def jump_right(self, ticks: int = 24) -> int:
        """Jump once while strafing right, then release lateral input."""
        return await self._walk(ticks, strafe=-1, jump_first=True)

    @contextmanager
    def _active_motion(self):
        """The action lock is held from admission through physical release."""
        if self._active_done is not None:
            raise RuntimeError("movement is already active")
        self._stop_requested = False
        self._explicit_stop_owner = None
        self._completed_stop_pose = None
        done = self._active_done = asyncio.Event()
        try:
            yield done
        finally:
            self._explicit_stop_owner = None
            self._active_done = None
            done.set()

    def _ground_motion(self):
        if self._closing:
            raise ConnectionError("movement is closed")
        self._require_ground_input()
        self._require_prediction()
        self._clear_manual_input()
        return self._active_motion()

    async def _ground_inputs(self, budget, next_frame, *, bound=False):
        """Straight walking, direct tracking and the last clear sweep to an item."""
        epoch = self._dimension_epoch
        first_handoff = budget.input_frames_handed_off
        try:
            await self._ensure_input_origin()
            for index in range(budget.remaining):
                if self._server_disconnected:
                    self._raise_server_disconnected()
                if self._stop_requested or epoch != self._dimension_epoch or self._changing_dimension or budget.expired():
                    break
                intent = await next_frame(index)
                if intent is None:
                    break
                moving = intent.steering.forward or intent.steering.backward or bool(intent.steering.strafe)
                moving = moving or any(intent.steering.move_vector or ())
                hooks = replace(intent.hooks, on_transport_send=budget.submission(moving))
                await self._send_input(replace(intent, hooks=hooks))
                await asyncio.sleep(0.05)
        finally:
            if not bound or budget.input_frames_handed_off != first_handoff:
                await self._release_ground(epoch, budget)

    async def _release_ground(self, epoch, budget):
        released = False
        try:
            for index in range(2):
                if index:
                    await asyncio.sleep(.05)
                if epoch != self._dimension_epoch or not self._can_send_input:
                    return
                handoffs = budget.release_frames_handed_off
                submission = budget.submission(False, business=False)
                await self._send_input(FrameIntent(hooks=SubmissionChecks(on_transport_send=submission)))
                if budget.release_frames_handed_off == handoffs:
                    return
            released = (epoch == self._dimension_epoch and self._can_send_input
                        and self._motion.unconfirmed_ground_release_tick is None)
        finally:
            budget.settle_input(released=released)
            if not released and epoch == self._dimension_epoch:
                self.defer_ground_release()

    async def _walk(self, ticks: int, *, forward: bool = False,
                    backward: bool = False, strafe: int = 0,
                    jump_first: bool = False, repeat_jump: bool = False,
                    jump_at: int | None = None) -> int:
        if jump_at is not None and (
                not isinstance(jump_at, int) or isinstance(jump_at, bool) or not 0 <= jump_at < ticks):
            raise ValueError("jump_at must be an integer frame inside ticks")

        async def frame(index):
            jump = (jump_first and index == 0 or jump_at == index or
                    repeat_jump and self._motion.jump.floor is None and not self._motion.jump_was_pressed)
            return FrameIntent(jump=JumpIntent(jump_pressed=jump),
                               steering=Steering(forward=forward, backward=backward, strafe=strafe))

        async with self._action_lock:
            with self._ground_motion():
                budget = NavigationBudget(allowance=ticks, deadline=None)
                await self._ground_inputs(budget, frame)
                return budget.input_frames_handed_off - budget.release_frames_handed_off

    def switch_follow_target(self, runtime_id: int) -> None:
        """Use a new runtime ID on the next active follow frame."""
        if self._follow_target_id is None or self._stop_requested:
            raise RuntimeError("no active entity follow")
        self._follow_target_id = runtime_id
