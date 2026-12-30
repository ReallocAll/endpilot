"""Creative flight action and prediction, using Movement's single input stream."""

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ._movement_intent import FlightIntent, FrameIntent, JumpIntent, Steering, SubmissionChecks
from .player_state import PlayerState
from .simulation import _REST_SPEED

if TYPE_CHECKING:
    from .movement import Movement


_FLIGHT_HORIZONTAL_ACCELERATION = 0.049
_FLIGHT_AIR_DRAG = 0.91
_FLIGHT_IDLE_DAMPING = 0.375
_FLIGHT_VERTICAL_DRAG = 0.6
_FLIGHT_HORIZONTAL_BRAKE = 1 - _FLIGHT_AIR_DRAG * _FLIGHT_IDLE_DAMPING
_FLIGHT_VERTICAL_BRAKE = 1 - _FLIGHT_VERTICAL_DRAG * _FLIGHT_IDLE_DAMPING
_FLIGHT_TAKEOFF_CLEARANCE = 1.5
# A normal grounded jump can still be airborne ten frames after the second press.
_FLIGHT_TAKEOFF_OBSERVATION = 10
_FLIGHT_BRAKING_TICKS = 8
_FLIGHT_HOVER_DRIFT = 0.0005
# Half a second at rest, plus two ticks for delivery and server sampling.
_FLIGHT_HOVER_TICKS = 12
# A rapid release and re-press can toggle Creative flight on the server.
_FLIGHT_JUMP_RELEASE_TICKS = 10

_FlightStatus = Literal["predicted_arrived", "blocked", "unknown", "budget", "stopped"]


@dataclass(frozen=True, slots=True)
class FlightResult:
    """Local flight prediction at return, with the number of submitted input frames."""

    status: _FlightStatus
    frames: int
    feet_position: tuple[float, float, float] | None


@dataclass(frozen=True, slots=True)
class FlightInput:
    vector: tuple[float, float] = (0.0, 0.0)
    vertical: int = 0
    yaw: float = 0.0

    def step(self, velocity):
        # BDS creative flight has no gravity. An idle axis damps differently
        # from a held direction. The packet still carries the actual keys.
        strafe, forward = self.vector
        vx, vy, vz = velocity
        if strafe or forward:
            sine, cosine = math.sin(self.yaw), math.cos(self.yaw)
            vx += _FLIGHT_HORIZONTAL_ACCELERATION * (strafe * cosine - forward * sine)
            vz += _FLIGHT_HORIZONTAL_ACCELERATION * (forward * cosine + strafe * sine)
            horizontal_drag = _FLIGHT_AIR_DRAG
        else:
            horizontal_drag = _FLIGHT_AIR_DRAG * _FLIGHT_IDLE_DAMPING
        if self.vertical:
            vy += 0.15 if self.vertical > 0 else -0.22
        elif not (strafe or forward):
            vy *= _FLIGHT_IDLE_DAMPING
        return (vx, vy, vz), (
            vx * horizontal_drag,
            vy * _FLIGHT_VERTICAL_DRAG,
            vz * horizontal_drag,
        )


class _FlightInterrupted(Exception):
    pass


class FlightControl:
    """Manage flight attempts; no independent transport, ticker or action lock."""

    def __init__(self, actor: "Movement") -> None:
        self._actor = actor
        self.start_tick: int | None = None

    def reset(self) -> None:
        self.start_tick = None

    async def set_flying(
        self, flying: bool, state: PlayerState, *, require_permission: bool = True
    ) -> None:
        """Submit the jump-key double tap or return if the current target matches.

        The server decides whether the switch takes effect.
        """
        actor = self._actor
        actor._require_prediction()
        authorization_revision = state.flight_authorization_revision

        def require_same_authorization():
            if authorization_revision != state.flight_authorization_revision:
                raise PermissionError(
                    "flight authorization changed during flight switch"
                )

        def before_send():
            require_same_authorization()
            state.flight_target(require_permission=require_permission)

        if require_permission:
            state.flight_target(require_permission=True)
        async with actor._action_lock:
            actor._require_prediction()
            require_same_authorization()
            await self._switch_flight(
                flying,
                state,
                require_permission,
                before_send,
                require_same_authorization,
            )

    async def _switch_flight(
        self,
        flying,
        state,
        require_permission,
        before_send,
        check_authorization,
        *,
        validate_step=None,
    ):
        actor = self._actor
        target, _ = state.flight_target(require_permission=require_permission)
        if target == flying:
            return
        if actor.input_position is None:
            await actor.wait_for_position_sync()
        for pressed, switch in ((True, None), (False, None), (True, flying)):
            check_authorization()
            target, revision = state.flight_target(
                require_permission=require_permission
            )
            if target == flying:
                return
            tick = await actor._send_input(FrameIntent(
                             jump=JumpIntent(jump_pressed=pressed),
                             air=FlightIntent(flight_switch=switch, flight_toggle=True),
                             steering=Steering(move_vector=actor._manual_directions()),
                             hooks=SubmissionChecks(before_send=before_send, validate_step=validate_step),
                         ))
            # An input already in the transport can finish after authorization changes.
            check_authorization()
            if switch is None:
                await actor._clock.wait_ticks(1)
        state.flight_submitted(flying, revision)
        self.start_tick = tick if flying else None

    def _flight_directions(self, dx, dz, tolerance, yaw):
        actor = self._actor
        vx, _, vz = actor._motion.velocity
        coast = (vx / _FLIGHT_HORIZONTAL_BRAKE, vz / _FLIGHT_HORIZONTAL_BRAKE)
        if math.hypot(dx - coast[0], dz - coast[1]) <= tolerance / 2:
            return 0.0, 0.0
        # Choose the impulse that would stop on the target if the next input
        # were neutral. Large errors use the full directional input.
        travel = 1 + _FLIGHT_AIR_DRAG / _FLIGHT_HORIZONTAL_BRAKE
        ax, az = dx / travel - vx, dz / travel - vz
        limit = max(_FLIGHT_HORIZONTAL_ACCELERATION, math.hypot(ax, az))
        sine, cosine = math.sin(yaw), math.cos(yaw)
        strafe = (ax * cosine + az * sine) / limit
        forward = (-ax * sine + az * cosine) / limit
        return (
            strafe if abs(strafe) > 0.01 else 0.0,
            forward if abs(forward) > 0.01 else 0.0,
        )

    def _flight_input(self, dx, dy, dz, horizontal_tolerance, vertical_tolerance):
        actor = self._actor
        yaw = math.radians(actor._rotation[1])
        vector = self._flight_directions(dx, dz, horizontal_tolerance, yaw)
        neutral = FlightInput(vector, 0, yaw)

        def vertical_error(frame):
            delta, velocity = frame.step(actor._motion.velocity)
            return abs(
                dy
                - delta[1]
                - velocity[1] * _FLIGHT_IDLE_DAMPING / _FLIGHT_VERTICAL_BRAKE
            )

        if vertical_error(neutral) <= vertical_tolerance / 2:
            return neutral
        release_tick = actor._motion.jump_release_clock_tick
        may_press = (
            actor._motion.jump_was_pressed
            or release_tick is None
            or actor._clock.tick - release_tick >= _FLIGHT_JUMP_RELEASE_TICKS
        )
        choices = (neutral, FlightInput(vector, -1, yaw))
        if may_press:
            choices += (FlightInput(vector, 1, yaw),)
        return min(choices, key=vertical_error)

    def _flight_braking_clearance(self, blocks, feet, command):
        # After this command the action may have to release both axes. Check
        # the submitted step and the remaining coast before pressing a key.
        actor = self._actor
        neutral = FlightInput()
        velocity = actor._motion.velocity
        known = True
        for frame in (command,) + (neutral,) * _FLIGHT_BRAKING_TICKS:
            delta, velocity = frame.step(velocity)
            next_feet = tuple(a + b for a, b in zip(feet, delta))
            clear = blocks.terrain.flight_clearance(feet, next_feet)
            if clear is False:
                return False
            known = known and clear is True
            feet = next_feet
            if math.hypot(*velocity) < 0.0001:
                break
        return True if known else None

    @staticmethod
    def _flight_target(feet_position, horizontal_tolerance, vertical_tolerance, ticks):
        target = tuple(map(float, feet_position))
        if len(target) != 3 or not all(map(math.isfinite, target)):
            raise ValueError("fly_to requires three finite feet coordinates")
        if not all(
            math.isfinite(value) and value > 0
            for value in (horizontal_tolerance, vertical_tolerance)
        ):
            raise ValueError("flight tolerances must be finite and positive")
        if type(ticks) is not int or ticks <= 0:
            raise ValueError("flight ticks must be a positive integer")
        return target

    async def fly_to(
        self,
        blocks,
        state: PlayerState,
        feet_position,
        *,
        horizontal_tolerance: float,
        vertical_tolerance: float,
        ticks: int,
    ) -> FlightResult:
        actor = self._actor
        target = self._flight_target(feet_position, horizontal_tolerance, vertical_tolerance, ticks)
        actor._check_pose_control()
        actor._require_prediction()
        state.flight_target(require_permission=True)
        if not state._flight_in_creative:
            raise PermissionError("fly_to requires ordinary Creative mode")
        authorization = state.flight_authorization_revision
        generation = actor._reports.pose_generation
        async with actor._action_lock:
            actor._check_pose_control()
            if (
                generation != actor._reports.pose_generation
                or authorization != state.flight_authorization_revision
            ):
                return FlightResult("stopped", 0, actor.state.feet_position)
            actor._require_ground_input()
            actor._require_prediction()
            flags = actor.packets.protocol.binding.ActorFlags

            def incompatible_pose():
                return (
                    actor._incompatible_pose()
                    or actor._actor_flag(flags.GLIDING)
                    or actor._actor_flag(flags.CRAWLING)
                )

            if actor._sneaking or actor._sprint_key or incompatible_pose():
                raise RuntimeError("fly_to requires the ordinary standing controls")
            first_tick = actor._tick
            deadline = actor._clock.get_tick() + ticks
            teleport = actor._reports.teleport_pending
            with actor._active_motion():
                status = None
                cruising = False

                def check_authorization():
                    if (
                        generation != actor._reports.pose_generation
                        or authorization != state.flight_authorization_revision
                    ):
                        raise _FlightInterrupted("stopped")

                def guard():
                    if actor._closing:
                        raise ConnectionError("movement closed during flight")
                    check_authorization()
                    if (
                        actor._stop_requested
                        or actor._changing_dimension
                        or actor._reports.teleport_pending not in (None, teleport)
                        or not state._flight_in_creative
                        or incompatible_pose()
                        or (
                            actor._entities is not None
                            and actor._entities.vehicle() is not None
                        )
                    ):
                        raise _FlightInterrupted("stopped")
                    if actor._clock.get_tick() >= deadline:
                        raise _FlightInterrupted("budget")

                def current_feet():
                    feet = actor.state.feet_position
                    if feet is None or not all(map(math.isfinite, feet)):
                        raise _FlightInterrupted("unknown")
                    return feet

                def require_clearance(start, end):
                    clear = blocks.terrain.flight_clearance(start, end)
                    if clear is not True:
                        raise _FlightInterrupted("blocked" if clear is False else "unknown")

                def validate_takeoff_step(origin, next_pos):
                    x, y, z = origin
                    nx, ny, nz = next_pos
                    require_clearance((x, y - 1.62, z), (nx, ny - 1.62, nz))

                try:
                    guard()
                    feet = current_feet()
                    flying, _ = state.flight_target(require_permission=True)
                    takeoff_height = feet[1] + _FLIGHT_TAKEOFF_CLEARANCE

                    def guard_takeoff():
                        guard()
                        x, y, z = current_feet()
                        require_clearance((x, y, z), (x, max(y, takeoff_height), z))

                    if flying:
                        require_clearance(feet, feet)
                    else:
                        guard_takeoff()
                    actor._clear_manual_input()
                    if not flying:
                        # Release a previous jump press before a new double tap.
                        if actor._motion.jump_was_pressed:
                            await actor._send_input(FrameIntent(hooks=SubmissionChecks(before_send=guard_takeoff, validate_step=validate_takeoff_step)))
                            await actor._clock.wait_ticks(1)
                        await self._switch_flight(
                            True,
                            state,
                            True,
                            guard_takeoff,
                            check_authorization,
                            validate_step=validate_takeoff_step,
                        )
                        await actor._clock.wait_ticks(1)
                    while state._observed_flying is not True:
                        guard()
                        if state.flight_target(require_permission=True)[0] is not True:
                            raise _FlightInterrupted("stopped")
                        start_tick = self.start_tick
                        if start_tick is None:
                            raise _FlightInterrupted("unknown")
                        grounding = actor._reports.server_grounding
                        if (
                            grounding is not None
                            and grounding[0] >= start_tick + _FLIGHT_TAKEOFF_OBSERVATION
                            and grounding[1] is False
                            and abs(grounding[3][1]) < _REST_SPEED
                        ):
                            break
                        await actor._send_input(FrameIntent(hooks=SubmissionChecks(before_send=guard, validate_step=validate_takeoff_step)))
                        await actor._clock.wait_ticks(1)
                    actor._finish_jump()
                    cruising = True
                    status = await self._fly_towards(
                        blocks,
                        state,
                        target,
                        horizontal_tolerance,
                        vertical_tolerance,
                        guard,
                    )
                except _FlightInterrupted as interruption:
                    status = interruption.args[0]
                finally:
                    if actor._tick > first_tick and status != "predicted_arrived":
                        sneak_changed = actor._sneaking
                        actor._sneaking = False
                        if (
                            actor._can_send_input
                            and generation == actor._reports.pose_generation
                        ):
                            actor._finish_jump()
                            release = None
                            feet = actor.state.feet_position
                            if cruising and all(
                                map(math.isfinite, (*feet, *actor._motion.velocity))
                            ):
                                neutral = FlightInput()
                                if (
                                    self._flight_braking_clearance(
                                        blocks, feet, neutral
                                    )
                                    is True
                                ):
                                    release = neutral
                            # A cancelled send may have put a jump press on the
                            # wire before its local key state could be committed.
                            if status is None:
                                actor._motion.jump_was_pressed = True
                            try:
                                await actor._send_input(FrameIntent(air=FlightIntent(flight=release), steering=Steering(sneak_changed=sneak_changed)))
                            except Exception:
                                if status is not None:
                                    raise
                        else:
                            actor._motion.jump_was_pressed = False
            return FlightResult(
                status, actor._tick - first_tick, actor.state.feet_position
            )

    async def _fly_towards(
        self, blocks, state, target, horizontal_tolerance, vertical_tolerance, guard
    ):
        actor = self._actor
        correction = actor._reports.last_correction_tick
        history: dict[int, FlightInput] = {}
        generation = actor._reports.pose_generation
        position_current = True
        hover_at = None
        settled = 0

        def replay_correction():
            nonlocal correction, history
            if correction == actor._reports.last_correction_tick:
                return True
            observed = actor._reports.server_grounding
            if (
                observed is None
                or observed[0] != actor._reports.last_correction_tick
                or generation != actor._reports.pose_generation
                or not actor._can_send_input
            ):
                return False
            correction, on_ground, origin, velocity = observed
            if actor.position is not origin:
                # A later authoritative position already replaced this correction.
                history.clear()
                return True
            history = {
                tick: frame for tick, frame in history.items() if tick > correction
            }
            if on_ground:
                return True
            # Advance only through inputs successfully sent after the corrected tick.
            for frame in history.values():
                delta, velocity = frame.step(velocity)
                origin = tuple(a + b for a, b in zip(origin, delta))
            actor._replay_flight_origin(origin, velocity)
            return True

        while True:
            guard()
            if (
                state.flight_target(require_permission=True)[0] is not True
                or actor._reports.observed_ground is True
            ):
                return "stopped"
            if not position_current:
                return "unknown"
            feet = actor.state.feet_position
            if feet is None or not all(map(math.isfinite, (*feet, *actor._motion.velocity))):
                return "unknown"
            dx, dy, dz = (goal - current for goal, current in zip(target, feet))
            frame = self._flight_input(
                dx, dy, dz, horizontal_tolerance, vertical_tolerance
            )
            clear = self._flight_braking_clearance(blocks, feet, frame)
            if clear is not True:
                return "blocked" if clear is False else "unknown"
            vx, vy, vz = actor._motion.velocity
            coast = (
                vx / _FLIGHT_HORIZONTAL_BRAKE,
                vy * _FLIGHT_IDLE_DAMPING / _FLIGHT_VERTICAL_BRAKE,
                vz / _FLIGHT_HORIZONTAL_BRAKE,
            )
            at_rest = (
                not (
                    any(frame.vector)
                    or frame.vertical
                    or actor._motion.jump_was_pressed
                    or actor._sneaking
                )
                and math.hypot(*coast) <= _FLIGHT_HOVER_DRIFT
                and math.hypot(dx, dz) <= horizontal_tolerance
                and abs(dy) <= vertical_tolerance
                and math.hypot(dx - coast[0], dz - coast[2]) <= horizontal_tolerance
                and abs(dy - coast[1]) <= vertical_tolerance
            )
            if not at_rest:
                hover_at = None
                settled = 0
            elif hover_at is None or math.dist(hover_at, feet) > _FLIGHT_HOVER_DRIFT:
                hover_at = feet
                settled = 0
            elif settled >= _FLIGHT_HOVER_TICKS:
                return "predicted_arrived"
            descending = frame.vertical < 0
            sneak_changed = descending != actor._sneaking
            actor._sneaking = descending
            try:
                tick = await actor._send_input(FrameIntent(
                                 air=FlightIntent(flight=frame),
                                 steering=Steering(sneak_changed=sneak_changed),
                                 hooks=SubmissionChecks(before_send=guard),
                             ))
                history[tick] = frame
                if at_rest:
                    settled += 1
                await actor._clock.wait_ticks(1)
            finally:
                # A timed-out or stopped action releases from the current prediction.
                position_current = replay_correction()
