"""Pose Evidence within one Movement input owner."""

import asyncio
import math
from collections.abc import Callable

from .navigation_terrain_facts import footprint_cells
from ._movement_prediction import JumpProjection
from ._movement_intent import ControlIntent, FrameIntent
from .compression import PacketConnection
from .player_state import PlayerState, movement_speed_attribute
from .simulation import (
    _GROUND_FRICTION,
)


from ._movement_types import (
    PredictionStep, _PoseIntent, PredictedLanding, _ACTOR_FLAGS, _ACTOR_FLAGS_EXTENDED
)


class PoseEvidence:
    def _clear_pose_observations(self, *, keep_actor_flags: bool = False) -> None:
        self._motion.fall_velocity = None
        self._motion.predicted_descent = None
        self._reports.invalidate_pose()
        if not keep_actor_flags:
            self._actor_flag_words.clear()
        self._pose_intents.clear()
        self._pose_candidate = None
        self._motion.retire_release_prediction()
        self._sneak_release_pending = False
        self._last_submitted_rotation = None
        self._sending_rotation = None

    def _finish_jump(self, *, keep_momentum=False) -> None:
        self._reports.jump_descent_correction = None
        self._discard_predicted_jump()
        self._motion.jump = self._motion.jump.without_flight() if keep_momentum else JumpProjection()

    def _invalidate_dismount_pose(self, correction_tick: int) -> None:
        self._positions.clear()
        self._updated.clear()
        self._ray_pose_current = False
        self._awaiting_dismount_pose = True
        self._reports.reset_grounding(max(self._reports.last_correction_tick, correction_tick - 1))
        self._motion.reset_velocity()

    def _require_ground_input(self) -> None:
        if self._entities is not None and self._entities.vehicle() is not None:
            raise RuntimeError("ground movement requires leaving the vehicle")
        if self._awaiting_dismount_pose:
            raise RuntimeError("player position is not synchronized after dismount")

    def _require_prediction(self) -> None:
        if not self._prediction_enabled:
            raise RuntimeError("movement prediction is disabled")

    @property
    def prediction_enabled(self) -> bool:
        return self._prediction_enabled

    def _require_prediction_toggle_stance(self, player_state: PlayerState) -> None:
        self._check_pose_control()
        self._require_input()
        self._require_ground_input()
        self._clock.get_tick()
        if (self._active_done is not None or self._move_target is not None or self._held_controls
                or self._pending_glide_starts or self._motion.jump_was_pressed
                or self._sprint_key or self._sprinting or self._sneaking):
            raise RuntimeError("movement prediction cannot change while movement controls are active")
        flags = self.packets.protocol.binding.ActorFlags
        if (self._incompatible_pose() or self._gliding_or_crawling() or self._actor_flag(flags.SNEAKING)
                or self._swimming or (self._swim_submitted and self._swim_submitted[1])
                or player_state.abilities.flying or player_state.flight_target(require_permission=False)[0]):
            raise RuntimeError("movement prediction can only change in the standing pose")
        if (self._reports.observed_ground is not True or self._reports.teleport_pending is not None
                or self.observed_feet_position is None
                or self._stationary_mining_pose() is None or any(self._motion.velocity)):
            raise RuntimeError("movement prediction requires a synchronized stationary player")

    async def set_prediction_enabled(self, enabled: bool, player_state: PlayerState) -> None:
        self._require_input()
        if enabled == self._prediction_enabled:
            return
        self._require_prediction_toggle_stance(player_state)
        async with self._action_lock:
            self._require_input()
            if enabled == self._prediction_enabled:
                return
            self._require_prediction_toggle_stance(player_state)
            self._clear_manual_input()
            self._finish_jump()
            self._motion.pending_landing = None
            self._sprint_release_pending = False
            self._motion.fall_velocity = None
            self._prediction_enabled = enabled

    def _actor_flag(self, flag: int) -> bool | None:
        index = _ACTOR_FLAGS if flag < 64 else _ACTOR_FLAGS_EXTENDED
        word = self._actor_flag_words.get(index)
        return None if word is None else bool(word & (1 << (flag % 64)))

    def _incompatible_pose(self) -> bool:
        b = self.packets.protocol.binding
        return any(self._actor_flag(flag) for flag in (b.ActorFlags.RIDING, b.ActorFlags.SWIMMING, b.ActorFlags.SLEEPING))

    def _gliding_or_crawling(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return any(self._actor_flag(flag) or (flag in self._pose_intents and self._pose_intents[flag].enabled)
                   for flag in (flags.GLIDING, flags.CRAWLING))

    def _standing_jump_pose(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return (self._prediction_enabled and self._reports.teleport_pending is None and self.observed_feet_position is not None
                and not self._sneaking and not self._gliding_or_crawling()
                and all(self._actor_flag(flag) is False for flag in
                        (flags.RIDING, flags.SWIMMING, flags.SLEEPING, flags.GLIDING, flags.CRAWLING, flags.SNEAKING))
                and self._gap_jump_allowed is not None and self._gap_jump_allowed())

    def _subscribe_predicted_landings(self, callback: Callable[[PredictedLanding], None]) -> Callable[[], None]:
        token = object()
        observers = self._predicted_landing_observers
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)
            if not observers:
                self._discard_predicted_jump()

        return unsubscribe

    def _discard_predicted_jump(self) -> None:
        self._motion.predicted_jump = None

    def _end_predicted_landing_observation(self) -> None:
        self._discard_predicted_jump()
        self._predicted_landing_observers.clear()

    def _publish_predicted_landing(self, event: PredictedLanding) -> None:
        for callback in tuple(self._predicted_landing_observers.values()):
            try:
                callback(event)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "predicted landing observer failed", "exception": error, "callback": callback,
                })

    def _subscribe_prediction_steps(self, callback: Callable[[PredictionStep], None]) -> Callable[[], None]:
        return PacketConnection._subscribe_input_submission(self._prediction_observers, callback)

    def _invalidate_prediction_pose(self) -> None:
        # Remember a disqualifying pose even if it clears before send returns.
        self._reports.prediction_pose_revision += 1
        self._motion.retire_release_prediction()
        self._reports.ground_move = None
        self._reports.jump_descent_correction = None
        self._discard_predicted_jump()
        self._motion.predicted_descent = None
        self._idle_motion.invalidate_pose()

    def _nonordinary_prediction_flags(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return any(self._actor_flag(flag) for flag in (flags.RIDING, flags.GLIDING, flags.SLEEPING))

    def _ordinary_prediction_pose(self):
        if not self._prediction_enabled:
            return None
        ride_epoch = self._entities._own_unmounted_epoch if self._entities is not None else 0
        if (not self._can_send_input or not self._ray_pose_current or ride_epoch is None
                or ride_epoch != self._observed_feet_ride_epoch
                or self._prediction_flying is not None and self._prediction_flying()):
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if self._nonordinary_prediction_flags():
            return None
        glide = self._pose_intents.get(flags.GLIDING)
        if glide is not None and glide.enabled:
            return None
        return (ride_epoch, self._reports.prediction_pose_revision, self._actor_flag(flags.SNEAKING),
                self._actor_flag(flags.CRAWLING), self._swimming)

    def _matches_jump_pose(self, launch, *, owns_sneak):
        current = self._ordinary_prediction_pose()
        if current is None or launch is None:
            return False
        # A sneak echo can arrive during ascent or after the release frame.
        if owns_sneak:
            ride, revision, _, crawl, swim = current
            current = (ride, revision, launch[2], crawl, swim)
        return current == launch

    @staticmethod
    def _dry_prediction_pose(pose):
        """Absent and clear swimming metadata are equivalent only for proved dry motion."""
        return (*pose[:-1], False) if pose is not None and pose[-1] is None else pose

    def _ground_speed_pose(self, *, airborne_stop=False):
        if self._server_disconnected or self._swimming or (self._reports.observed_ground is False and not airborne_stop):
            return None
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            position_sequence = self._positions.sequence if airborne_stop or self._reports.observed_ground is not True else None
            return self._active_done, self._reports.pose_generation, self._reports.correction_count, (*pose, position_sequence)
        return None

    @staticmethod
    def _ground_speed_stance_matches(submitted, current) -> bool:
        if submitted == current:
            return True
        ride_epoch, revision, sneaking, crawling, swimming, position_sequence = submitted
        # The first clear crawl flag can confirm an already grounded, unsneaking walk.
        return (position_sequence is None and sneaking is False and crawling is None and swimming is False
                and current == (ride_epoch, revision, False, False, False, None))

    def _ground_speed_pose_matches(self, submitted, current, *, same_action=True) -> bool:
        return (submitted is not None and current is not None
                and (not same_action or submitted[0] is current[0]) and submitted[1:3] == current[1:3]
                and self._ground_speed_stance_matches(submitted[3], current[3]))

    def _record_speed_input(self, frame, sprinting):
        self._ground_speed_inputs.append(frame)
        tick, pose, moving, *_ = frame
        span = self._ground_sprint_span
        if not sprinting or not moving or pose[0] is None:
            self._ground_sprint_span = None
            return
        start = span[0] if span and span[1] + 1 == tick and span[2] == pose else tick
        self._ground_sprint_span = start, tick, pose

    def _ground_speed_input_current(self, frame) -> bool:
        tick, submitted_pose, moving, can_reset, proposed, airborne_stop = frame
        pose = self._ground_speed_pose(airborne_stop=airborne_stop)
        if self._ground_speed_pose_matches(submitted_pose, pose):
            return True
        # An accepted release may be corrected on the same footing before or after send returns.
        grounding = self._reports.server_grounding
        return (not airborne_stop and not moving and can_reset and pose is not None and grounding is not None
                and grounding[:2] == (tick, True) and grounding[2] is self.position
                and pose[:2] == submitted_pose[:2] and pose[2] == submitted_pose[2] + 1
                and self._ground_speed_stance_matches(submitted_pose[3], pose[3])
                and math.dist(grounding[2], proposed) <= .001)

    def _ground_speed_corrected_stop(self, stop) -> bool:
        frame, sequence, boost, world = stop
        if world is None or boost is None or boost is not self._observed_sprint_speed_at:
            return False
        blocks, dimension, epoch, strip = world
        tick, submitted_pose, _, _, proposed, _ = frame
        grounding = self._reports.server_grounding
        pose = self._ground_speed_pose()
        if (pose is None or pose[0] is None or grounding is None or grounding[:2] != (tick, True)
                or grounding[2] is not self.position or pose[:2] != submitted_pose[:2]
                or boost[1] != submitted_pose[1]
                or pose[2] != submitted_pose[2] + 1 or self._positions.sequence != sequence + 1
                or not self._ground_speed_stance_matches(submitted_pose[3], pose[3])
                or self._reports.external_motion_position_sequence in (sequence, self._positions.sequence)
                or self._reports.teleport_pending is not None or self._motion.pending_landing is not None
                or self._motion.jump.floor is not None or self._motion.unconfirmed_ground_release_tick is not None
                or self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch):
            return False
        # The next cleanup slot may have coasted from the corrected position.
        corrected = grounding[2]
        expected = corrected
        if self._tick == tick + 2 and self._ground_speed_inputs:
            later = self._ground_speed_inputs[-1]
            if later[0] != tick + 1 or later[2] or not later[3] or not self._ground_speed_input_current(later):
                return False
            expected = later[4]
        elif self._tick != tick + 1:
            return False
        current = self._positions.input_origin
        if current is not expected:
            return False
        vx, _, vz = self._motion.velocity
        tail = (current[0] + vx / (1 - _GROUND_FRICTION), current[1], current[2] + vz / (1 - _GROUND_FRICTION))
        cell = self._foot_cell(proposed)
        points = (proposed, corrected, current, tail)
        if not all(all(map(math.isfinite, point)) and abs(point[1] - (cell[1] + 1.62)) <= .001 for point in points):
            return False
        # Only the checked sprint strip can authorize a coast past the
        # corrected cell. A follow stop still has to stay in that cell.
        if any(self._foot_cell(point) != cell for point in (points if strip is None else (corrected,))):
            return False
        return all((strip is None or touched in strip) and blocks.terrain.cruise_stance(touched)
                   for a, b in zip(points, points[1:])
                   for touched in footprint_cells(a[0], cell[1], a[2], b[0] - a[0], b[2] - a[2]))

    def _corrected_walk_speed_release(self, tick: int) -> bool:
        """Correlate a turn's neutral input with a grounded correction."""
        if not self._ground_speed_inputs or self._tick != tick + 1:
            return False
        frame = self._ground_speed_inputs[-1]
        if self._ground_stop_input is not None and self._ground_stop_input[0] is frame:
            return False  # Explicit stops have separate world and stance checks.
        sent, before, moving, checked, proposed, airborne = frame
        boost = self._observed_sprint_speed_at
        if (sent != tick or moving or not checked or airborne or before[0] is None
                or boost is None or boost[3] != before or self._sprinting):
            return False
        # A provisional stance carries its position sequence. Once grounded,
        # use only the immediately preceding movement that triggered the burst.
        sequence = before[3][-1]
        if sequence is None and boost[0] == tick - 1:
            sequence = self._ground_speed_moved_sequence
        pose = self._ground_speed_pose()
        ground = self._reports.server_grounding
        return (sequence is not None and self._positions.sequence == sequence + 1
                and pose is not None and pose[:2] == before[:2] and pose[2] == before[2] + 1
                and pose[3] == (*before[3][:-1], None)
                and ground is not None and ground[:2] == (tick, True)
                and ground[2] is self.position is self._positions.input_origin
                and self._reports.external_motion_position_sequence not in (sequence, sequence + 1)
                and self._reports.teleport_pending is None and not self._changing_dimension
                and self._motion.jump.floor is None and self._motion.pending_landing is None
                and self._motion.unconfirmed_ground_release_tick is None
                and self._foot_cell(ground[2]) == self._foot_cell(proposed)
                and abs(ground[2][1] - proposed[1]) <= .001)

    def _observe_movement_speed(self, packet) -> None:
        speed = movement_speed_attribute(packet)
        if speed is None:
            return
        tick = int(getattr(packet, "tick", 0))
        if tick and tick < self._movement_speed_tick:
            return

        attr = next(a for a in packet.attribute_data if str(a.name) == "minecraft:movement")
        mods = attr.modifiers
        vanilla = math.isclose(attr.default_value, .10, abs_tol=1e-6)
        walk_speed = math.isclose(speed, .10, abs_tol=1e-6)
        walking = vanilla and not mods and walk_speed
        # A repeated reply cannot become ground evidence after its input pose expires.
        if (walking and tick and tick == self._movement_speed_tick
                and math.isclose(self._movement_speed, .10, abs_tol=1e-6)):
            return
        submitted = next((frame for frame in self._ground_speed_inputs
                          if frame[0] == tick and self._ground_speed_input_current(frame)), None)
        stop = self._ground_stop_input
        request = self._navigation_ground_speed
        requested = walking and request is not None and tick == request.tick
        if requested and (stop is None or submitted is not stop[0] or not self._navigation_speed_stance_current(request)):
            return
        late_stop = corrected_stop = False
        if walk_speed and self._observed_sprint_speed_at is not None:
            released = submitted is not None and (submitted[3] or (submitted[2] and tick == self.route_signals.sprint_reset_walk_tick))
            if not walking or tick <= self._movement_speed_tick:
                return
            if not released and stop is not None:
                frame, sequence, sprint, _ = stop
                corrected_stop = (frame[0] == tick and any(item is frame for item in self._ground_speed_inputs)
                                  and self._ground_speed_corrected_stop(stop))
                owner = frame[1][0]
                pose = self._ground_speed_pose()
                # A completed action may receive its final speed reply after releasing the lock.
                late_stop = (owner is not None and owner.is_set() and owner is not self._active_done
                             and frame[0] == tick and 0 < self._tick - tick <= self._ground_speed_inputs.maxlen
                             and any(item is frame for item in self._ground_speed_inputs)
                             and self._reports.observed_ground is True and self._reports.teleport_pending is None
                             and not (self._sprinting or self._motion.jump_was_pressed)
                             and self._ground_speed_pose_matches(frame[1], pose, same_action=False)
                             and self._positions.sequence == sequence and self._positions.input_origin == frame[4]
                             and sprint is self._observed_sprint_speed_at)
            if not (released or late_stop or corrected_stop):
                corrected_stop = self._corrected_walk_speed_release(tick)
            if not (released or late_stop or corrected_stop):
                return

        self._movement_speed = speed
        self._movement_speed_reported = True
        self._movement_speed_tick = max(tick, self._movement_speed_tick)
        self._observed_sprint_speed_at = None
        stamp = tick, self._reports.pose_generation
        if walking:
            if late_stop or corrected_stop or (submitted is not None and submitted[5]):
                # Corrected, airborne, and finished releases establish speed alone.
                return
            if requested:
                request.confirmed = True
                self.route_signals.notify()
                return
            previous = self._observed_walk_speed_at
            if previous is None or previous[1] != stamp[1] or tick > previous[0]:
                self._observed_walk_speed_at = stamp
            self.route_signals.notify()
        elif vanilla and math.isclose(speed, .13, abs_tol=1e-6) and len(mods) == 1:
            b = self.packets.protocol.binding
            mod = mods[0]
            if (str(mod.id) == "d208fc00-42aa-4aad-9276-d5446530de43"
                    and str(mod.name) == "Sprinting speed boost"
                    and mod.operation == b.AttributeModifierOperation.OPERATION_MULTIPLY_TOTAL
                    and mod.operand == b.AttributeOperands.OPERAND_CURRENT
                    and math.isclose(mod.amount, .30, abs_tol=1e-6)):
                # A boost can acknowledge an early frame of a still-held sprint
                # after it has left the short release history. Only that boost
                # may use the uninterrupted run of identical input poses.
                pose = submitted[1] if submitted and submitted[2] else None
                span = self._ground_sprint_span
                if (submitted is None and span and span[0] <= tick <= span[1]
                        and self._sprint_key and self._ground_speed_pose_matches(span[2], self._ground_speed_pose())):
                    pose = span[2]
                self._observed_sprint_speed_at = (*stamp, self._tick, pose)

    def _observe_pose_intent(self, flag: int) -> None:
        value = self._actor_flag(flag)
        intent = self._pose_intents.get(flag)
        if intent is not None:
            intent.observe(value)
            if intent.confirmed:
                del self._pose_intents[flag]
        candidate = self._pose_candidate
        if candidate is not None and candidate[0] == flag:
            candidate[1].observe(value)

    def _want_pose_change(self, flag: int, enabled: bool) -> bool:
        intent = self._pose_intents.get(flag)
        current = self._actor_flag(flag) if intent is None else intent.enabled
        return current is not True if enabled else current is True

    async def _send_pose(self, flag, enabled: bool, generation: int) -> int:
        previous = self._pose_intents.get(flag)
        observed = self._actor_flag(flag)
        # On a reversal, an unchanged flag can predate both requests.
        awaiting_opposite = previous is not None and observed is not (not enabled)
        candidate = _PoseIntent(enabled, awaiting_opposite)
        action = ("START_" if enabled else "STOP_") + flag.name
        # Both intents observe packets until the action lock holder learns the send outcome.
        self._pose_candidate = (flag, candidate)
        try:
            tick = await self._send_input(FrameIntent(manual=ControlIntent(manual_input=True, pose_action=action)))
        finally:
            self._pose_candidate = None
        if generation == self._reports.pose_generation and not self._changing_dimension:
            if candidate.confirmed:
                self._pose_intents.pop(flag, None)
            else:
                self._pose_intents[flag] = candidate
        return tick
