"""Replay corrections and verify contact across a two-jump chain."""

from __future__ import annotations

import math
from dataclasses import replace
from time import perf_counter_ns

from .navigation_terrain_facts import footprint_cells
from ._route_state import CONTROL_RELEASE
from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks
from ._parkour_motion import (
    _PARKOUR_BRAKES,
    _PARKOUR_FLIGHT_LIMIT,
    _PARKOUR_RUNUP_LIMIT,
    _parkour_first_contacts,
    _parkour_goal_stop,
    _parkour_predict_stop,
    _parkour_runway_coast,
    _parkour_second_launch,
    _parkour_supported_footprint,
    _parkour_top_support,
    _ParkourChainInput,
    _ParkourChainPose,
)
from ._route_pacing import wait_walk_slot
from ._route_motion import (
    _GAP_SETTLE_FRAMES,
    _SPRINT_FORWARD_THRESHOLD,
    _block_column,
    _StraightWalkUnsafe,
    _walking_footprint,
    _WalkInterrupted,
)
from .client_clock import _next_input_slot
from .simulation import _AIR_FRICTION, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _REST_SPEED



class ParkourChain:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing, chain):
        self.source = source
        self.landing = landing
        self.chain = chain
        position = self.owner.actor.input_position
        self.prediction_pose = self.owner.actor._ordinary_prediction_pose()
        supported_arrival = (
            self.source in self.owner.launch.parkour_ground_cells
            and self.owner.surfaces.parkour_pose_stamp() == self.owner.launch.parkour_landing_stamp
            and self.owner.motion.jump.floor is None
            and abs(position[1] - self.source[1] - 1.62) <= 0.001
        )
        standing = supported_arrival or (
            self.owner.reports.observed_ground is True and self.owner.actor._at_standing_height(self.source[1], tolerance=0.001)
        )
        if (
            self.owner.reports.teleport_pending is not None
            or self.owner.motion.jump_was_pressed
            or self.owner.motion.jump.tick is not None
            or self.owner.motion.pending_landing is not None
            or self.prediction_pose is None
            or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
            or not standing
            or not self.owner.surfaces.at_center(self.source, position[0], position[2])
            or self.owner.surfaces.horizontal_speed() >= _REST_SPEED
        ):
            return self.owner.abandon("unknown", "position_changed")
        # Two stock flights plus the runway, the handoff and a grounded coast.
        reserved = 2 * _PARKOUR_FLIGHT_LIMIT + 14
        if not self.owner.budget.fits(reserved):
            return self.owner.outcome("budget")

        self.level = self.feet(position)[1]
        self.yaw = self.chain.first_yaw
        if self.yaw is None:
            self.yaw = math.atan2(self.source[0] - self.chain.middle[0], self.chain.middle[2] - self.source[2])
        self.pose = _ParkourChainPose(self.feet(position), self.owner.motion.velocity)
        self.generation, self.correction, self.observed = (
            self.owner.reports.pose_generation,
            self.owner.reports.last_correction_tick,
            self.owner.actor.position,
        )
        self.correction_count = self.owner.reports.correction_count
        self.position_sequence = self.owner.actor._positions.sequence
        self.sent_tick = self.sprint_tick = self.owner.actor._tick
        self.history: dict[int, tuple[_ParkourChainInput, _ParkourChainPose]] = {}
        self.slot = perf_counter_ns()
        self.settled = False
        self.second_yaw = self.yaw
        self.second_drive_frames = 1
        self.second_launch_tick = self.confirmed_after = None
        self.middle_touched = self.final_touched = False
        self.middle_hold_sent = False
        self.silent = True
        self.silent_rebased = False
        self.last_submitted_direction = False
        self.rest_frames = 0
        self.landing_columns = frozenset({(self.landing[0], self.landing[2])})

        return await self.drive()

    def feet(self, eye):
        return eye[0], eye[1] - 1.62, eye[2]

    def controls_pending(self):
        return self.last_submitted_direction or self.owner.actor._sprinting or self.owner.motion.jump_was_pressed

    def neutral_stop(self, start, *, finish_driving=False):
        for tick in range(self.sent_tick, self.sent_tick + _PARKOUR_FLIGHT_LIMIT):
            drive = float(finish_driving and tick - self.second_launch_tick < self.second_drive_frames)
            frame = _ParkourChainInput(self.second_yaw, drive, self.owner.actor._movement_speed)
            start = frame.advance(self.owner.world.blocks, self.chain.runway, self.level, tick, start)
            if start is None:
                return None
            if start.launch_tick is None:
                return _parkour_predict_stop(
                    self.owner.world.blocks, self.landing, start.feet, start.velocity, frame.yaw, frame.speed
                )
        return None

    def preserves_landing_margin(self, committed, point, velocity, replayed):
        sustained = self.second_drive_frames > 2
        reference = self.neutral_stop(self.pose, finish_driving=sustained)
        if reference is None:
            return False
        corrected_stop = self.neutral_stop(replayed, finish_driving=sustained)
        if corrected_stop is None:
            return False
        if sustained:
            # Recheck the remaining drive and require full support even between the two stops.
            x, _, z = reference
            nx, _, nz = corrected_stop
            return self.owner.world.blocks.terrain.flight_clearance(reference, corrected_stop) is True and all(
                self.owner.world.blocks._parkour_support(cell) is True
                for cell in footprint_cells(x, self.landing[1] - 1, z, nx - x, nz - z)
            )
        for axis in (0, 2):
            drift = abs(point[axis] - committed.feet[axis])
            drift += (abs(velocity[axis] - committed.velocity[axis]) + _REST_SPEED) / (1 - _AIR_FRICTION)
            inset = _PLAYER_HALF_WIDTH + drift
            if not self.landing[axis] + inset < reference[axis] < self.landing[axis] + 1 - inset:
                return False
        return _walking_footprint(self.landing[1], corrected_stop[0], corrected_stop[2]) == {self.landing}

    def replay_correction(self):
        current_pose = self.owner.actor._ordinary_prediction_pose()
        if (
            self.generation != self.owner.reports.pose_generation
            or self.owner.reports.teleport_pending is not None
            or current_pose is None
            or current_pose[:2] != self.prediction_pose[:2]
        ):
            return False
        new_corrections = self.owner.reports.correction_count - self.correction_count
        if self.second_launch_tick is not None and (
            new_corrections > 1 or (new_corrections and self.owner.reports.last_correction_tick == self.correction)
        ):
            # The ordinary observer exposes only the latest accepted correction.
            self.silent = False
        self.correction_count = self.owner.reports.correction_count
        latest_sequence = self.owner.actor._positions.sequence
        if self.owner.reports.last_correction_tick == self.correction:
            if new_corrections:
                self.final_touched = False
                self.rest_frames = 0
            return self.owner.actor.position is self.observed and latest_sequence == self.position_sequence
        feedback = self.owner.reports.server_grounding
        if (
            feedback is None
            or feedback[0] != self.owner.reports.last_correction_tick
            or self.owner.actor.position is not feedback[2]
            or not self.correction < feedback[0] < self.sent_tick
            or feedback[0] not in self.history
        ):
            return False
        if latest_sequence != self.position_sequence + 1:
            # The correction replaced another position that this action did not consume.
            self.silent = False
        tick, grounded, corrected, velocity = feedback
        _, committed = self.history[tick]
        point = self.feet(corrected)
        if (
            grounded != (committed.launch_tick is None)
            or not all(map(math.isfinite, (*point, *velocity)))
            or self.owner.world.blocks.terrain.flight_clearance(point, point) is not True
        ):
            return False
        confirms_landing = (
            grounded
            and self.second_launch_tick is not None
            and tick > self.second_launch_tick
            and committed.platform == self.landing
        )
        if grounded:
            supports = self.chain.runway if committed.platform is None else (committed.platform,)
            if (
                abs(point[1] - self.level) > 0.001
                or (confirms_landing and _block_column(point[0], point[2]) != (self.landing[0], self.landing[2]))
                or not any(
                    _parkour_top_support(self.owner.world.blocks, cell, point[0], point[2]) is True for cell in supports
                )
            ):
                return False
            # Vanilla can report idle gravity on a grounded correction.
            velocity = (velocity[0], 0.0, velocity[2])
        elif not self.level < point[1] <= self.level + 1.30:
            return False
        replayed = replace(committed, feet=point, velocity=velocity, rise=velocity[1])
        rebuilt = {}
        for index in range(tick + 1, self.sent_tick):
            if index not in self.history:
                return False
            frame, _ = self.history[index]
            replayed = frame.advance(self.owner.world.blocks, self.chain.runway, self.level, index, replayed)
            if replayed is None:
                return False
            rebuilt[index] = frame, replayed
        if self.second_launch_tick is not None and tick >= self.second_launch_tick and not grounded:
            self.confirmed_after = None
            # Require a new descending submission after the unique compatible airborne rebase.
            if (
                self.silent
                and not self.silent_rebased
                and new_corrections == 1
                and not self.final_touched
                and committed.platform == replayed.platform == self.landing
                and committed.launch_tick == replayed.launch_tick == self.second_launch_tick
                and committed.rise > 0
                and velocity[1] > 0
                and abs(point[1] - committed.feet[1]) <= _POSE_TOLERANCE
                and abs(velocity[1] - committed.rise) <= _POSE_TOLERANCE
                and not any(
                    frame.launch_to is not None
                    or frame.direction
                    and (
                        self.second_drive_frames <= 2
                        or frame.direction != 1.0
                        or frame.yaw != self.second_yaw
                        or index - self.second_launch_tick >= self.second_drive_frames
                    )
                    for index, (frame, _) in rebuilt.items()
                )
                and self.preserves_landing_margin(committed, point, velocity, replayed)
            ):
                self.silent_rebased = True
            else:
                self.silent = False
        self.history.clear()
        self.history.update(rebuilt)
        self.pose, self.correction, self.observed = replayed, tick, corrected
        self.position_sequence = latest_sequence
        if confirms_landing:
            self.confirmed_after = self.sent_tick
        else:
            # History replay can reconstruct contact, but cannot submit it again.
            self.final_touched = False
        self.rest_frames = 0
        self.owner.actor.replay_parkour(self.pose, self.level)
        return True

    def finish_from(self, point, velocity):
        return _parkour_second_launch(
            self.owner.world.blocks,
            self.chain.middle,
            self.landing,
            point,
            velocity,
            self.chain.second_drive_limit,
            full_support=self.chain.second_drive_limit > 1,
        )

    def finish_after_hold(self, pose):
        return _parkour_second_launch(
            self.owner.world.blocks,
            self.chain.middle,
            self.landing,
            pose.feet,
            pose.velocity,
            max(2, self.chain.second_drive_limit),
            full_support=True,
        )

    def first_jump_is_safe(self):
        contacts = _parkour_first_contacts(self.owner.world.blocks, self.pose, self.yaw, self.chain.middle)
        return bool(contacts) and all(self.finish_from(*contact) is not None for contact in contacts)

    def checked_middle_hold(self, speed):
        # Keep the second flight, settle checks and release within the original budget.
        reserve = _PARKOUR_FLIGHT_LIMIT + 2 * _GAP_SETTLE_FRAMES + 4
        if (
            self.middle_hold_sent
            or not self.owner.budget.fits(reserve)
        ):
            return None

        def second_after(hold):
            after = hold.advance(self.owner.world.blocks, self.chain.runway, self.level, self.sent_tick, self.pose)
            if after is not None and _parkour_runway_coast(self.owner.world.blocks, (self.chain.middle,), after):
                return self.finish_after_hold(after)
            return None

        neutral = _ParkourChainInput(self.yaw, 0.0, speed)
        if (finish := second_after(neutral)) is None:
            return None
        if finish[1] > 2:
            # For a sustained second jump, keep sprint through the grounded handoff
            # when both observed speeds admit a shorter flight input and a safe stop.
            forward = _ParkourChainInput(self.yaw, _SPRINT_FORWARD_THRESHOLD, speed)
            if all(
                (next_finish := second_after(replace(forward, speed=value))) is not None
                and next_finish[1] < finish[1]
                for value in (0.10, 0.13)
            ):
                return forward
        return neutral

    async def drive(self):
        self.owner.actor.steer_sprint(True)
        self.owner.travel.use_ground_velocity = True
        try:
            while True:
                wait_deadline = self.owner.parkour_control_deadline if self.controls_pending() else None
                async with self.owner.control_window(wait_deadline):
                    self.slot = await wait_walk_slot(self.slot)
                    self.owner.check_control_budget(wait_deadline)
                if (result := self.owner.interrupted()) is not None:
                    return result
                self.owner.actor._require_follow_reader()
                if self.owner.actor._tick != self.sent_tick or not self.replay_correction():
                    return self.owner.abandon("unknown", "position_changed")
                if (
                    not self.owner.actor._parkour_motion(self.owner.world.blocks, self.sprint_tick)
                    or _parkour_top_support(
                        self.owner.world.blocks, self.chain.middle, self.chain.middle[0] + 0.5, self.chain.middle[2] + 0.5
                    )
                    is not True
                    or _parkour_top_support(self.owner.world.blocks, self.landing, self.landing[0] + 0.5, self.landing[2] + 0.5) is not True
                ):
                    return self.owner.abandon("unknown", "edge_unavailable")

                point = self.pose.feet
                grounded = self.pose.launch_tick is None
                resting = (
                    self.pose.platform == self.landing
                    and grounded
                    and _parkour_goal_stop(self.owner.world.blocks, self.landing, point, self.pose.velocity) is True
                    and not (self.owner.actor._sprint_key or self.controls_pending())
                )
                if not resting:
                    self.rest_frames = 0
                pending = (self.second_launch_tick, self.landing[1], self.landing_columns)
                confirmed = self.confirmed_after is not None and self.sent_tick > self.confirmed_after
                silent_arrival = (
                    self.silent
                    and self.final_touched
                    and self.rest_frames >= _GAP_SETTLE_FRAMES
                    and self.owner.motion.pending_landing == pending
                    and _parkour_supported_footprint(self.owner.world.blocks, self.landing, point)
                )
                if resting and (confirmed or silent_arrival):
                    self.settled = True
                    self.owner.settled_controls()
                    if self.owner.motion.pending_landing == pending:
                        self.owner.actor.finish_landing()
                    self.owner.actor.stop_landing_drift()
                    return None
                if self.rest_frames >= 2 * _GAP_SETTLE_FRAMES:
                    return self.owner.abandon("unknown", "landing_unconfirmed")
                if self.owner.budget.remaining <= 0:
                    return self.owner.outcome("budget")
                speed = self.owner.actor._movement_speed
                holding_middle = False
                if self.pose.platform is None:
                    frame = _ParkourChainInput(self.yaw, 1.0, speed)
                    if self.sent_tick - self.sprint_tick >= _PARKOUR_RUNUP_LIMIT:
                        return self.owner.abandon("unknown", "edge_unavailable")
                    if (
                        (self.chain.second_drive_limit > 1 or _block_column(point[0], point[2]) != (self.source[0], self.source[2]))
                        and math.isclose(speed, 0.13, abs_tol=1e-6)
                        and self.first_jump_is_safe()
                    ):
                        frame = replace(frame, launch_to=self.chain.middle)
                elif self.pose.platform == self.chain.middle:
                    frame = _ParkourChainInput(self.yaw, 1.0, speed)
                    if grounded:
                        if not self.middle_touched:
                            return self.owner.abandon("unknown", "landing_unconfirmed")
                        if self.middle_hold_sent:
                            finish = self.finish_after_hold(self.pose)
                            if finish is None:
                                return self.owner.abandon("unknown", "edge_unavailable")
                            self.second_yaw, self.second_drive_frames = finish
                            frame = _ParkourChainInput(self.second_yaw, 1.0, speed, self.landing)
                        elif (finish := self.finish_from(point, self.pose.velocity)) is not None:
                            self.second_yaw, self.second_drive_frames = finish
                            hold = self.checked_middle_hold(speed)
                            holding_middle = hold is not None
                            frame = hold or _ParkourChainInput(self.second_yaw, 1.0, speed, self.landing)
                        else:
                            next_pose = frame.advance(self.owner.world.blocks, self.chain.runway, self.level, self.sent_tick, self.pose)
                            if next_pose is None or self.finish_from(next_pose.feet, next_pose.velocity) is None:
                                return self.owner.abandon("unknown", "edge_unavailable")
                elif (
                    not grounded
                    and self.second_launch_tick is not None
                    and self.sent_tick - self.second_launch_tick < self.second_drive_frames
                ):
                    frame = _ParkourChainInput(self.second_yaw, 1.0, speed)
                else:
                    self.owner.actor.release_sprint_key()
                    frame = _ParkourChainInput(self.second_yaw, 0.0, speed)
                    if grounded and not (self.silent and self.silent_rebased and self.confirmed_after is None):
                        coast = _parkour_predict_stop(
                            self.owner.world.blocks, self.landing, point, self.pose.velocity, self.second_yaw, speed
                        )
                        full_support = self.middle_hold_sent or self.chain.second_drive_limit > 1
                        if (
                            coast is None
                            or self.pose.velocity[1] < 0
                            or (full_support and not _parkour_supported_footprint(self.owner.world.blocks, self.landing, coast))
                        ):
                            # At touchdown, prefer a verified stop farther inside the exact cell.
                            stops = [
                                (brake, stop)
                                for brake in _PARKOUR_BRAKES
                                if (
                                    stop := _parkour_predict_stop(
                                        self.owner.world.blocks,
                                        self.landing,
                                        point,
                                        self.pose.velocity,
                                        self.second_yaw,
                                        speed,
                                        brake,
                                    )
                                )
                                is not None
                                and (not full_support or _parkour_supported_footprint(self.owner.world.blocks, self.landing, stop))
                            ]
                            if not stops:
                                return self.owner.abandon("unknown", "edge_unavailable")
                            center = (self.landing[0] + 0.5, self.level, self.landing[2] + 0.5)
                            brake, _ = min(stops, key=lambda candidate: math.dist(candidate[1], center))
                            frame = replace(frame, direction=brake)

                if frame.direction and self.owner.budget.remaining < 3:
                    return self.owner.outcome("budget")
                proposal = frame.advance(self.owner.world.blocks, self.chain.runway, self.level, self.sent_tick, self.pose)
                if proposal is None:
                    return self.owner.abandon("unknown", "edge_unavailable")
                if proposal.platform is None and not _parkour_runway_coast(self.owner.world.blocks, self.chain.runway, proposal):
                    return self.owner.abandon("unknown", "edge_unavailable")

                target = frame.launch_to
                # The first neutral frame still releases controls from the prior input.
                send_deadline = (
                    self.owner.parkour_control_deadline
                    if frame.direction or target is not None or self.controls_pending()
                    else None
                )

                def validate(origin, end):
                    if not (math.dist(self.feet(origin), point) <= 0.001 and math.dist(self.feet(end), proposal.feet) <= 0.001):
                        raise _StraightWalkUnsafe
                    self.owner.check_control_budget(send_deadline)

                if target is not None and (self.owner.motion.jump.tick is not None or self.owner.motion.jump_was_pressed):
                    return self.owner.abandon("unknown", "position_changed")
                landing_target = None if target is None else (target[1], frozenset({(target[0], target[2])}))
                self.owner.actor._set_facing(0.0, math.degrees(frame.yaw))
                async with self.owner.control_window(send_deadline):
                    tick = await self.owner.send_input(FrameIntent(
                                     jump=JumpIntent(jump_pressed=target is not None, landing_target=landing_target),
                                     steering=Steering(move_vector=(0.0, frame.direction)),
                                     ground=GroundConstraints(predict_grounded=grounded),
                                     hooks=SubmissionChecks(validate_step=validate, track_controls=True),
                                 ), count_motion=bool(frame.direction), ground_release=CONTROL_RELEASE)
                assert tick == self.sent_tick
                self.last_submitted_direction = bool(frame.direction)
                self.history[tick] = frame, proposal
                if target == self.landing:
                    self.second_launch_tick = tick
                elif holding_middle:
                    self.middle_hold_sent = True
                if self.pose.launch_tick is not None and proposal.launch_tick is None:
                    if proposal.platform == self.chain.middle:
                        self.middle_touched = True
                    elif proposal.platform == self.landing:
                        self.final_touched = True
                if resting and frame.direction == 0.0:
                    self.rest_frames += 1
                self.pose = proposal
                self.sent_tick = tick + 1
                self.slot = _next_input_slot(self.slot, perf_counter_ns())
        except _WalkInterrupted as stop:
            return stop.result
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "edge_unavailable")
        finally:
            if not self.settled:
                self.owner.actor.release_sprint_key(preserve=True)
                self.owner.travel.use_ground_velocity = False
                if self.generation == self.owner.reports.pose_generation and not self.replay_correction():
                    self.owner.actor._finish_jump(keep_momentum=True)
