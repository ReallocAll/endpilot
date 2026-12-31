"""Control gap and parkour flights through correction and landing."""

from __future__ import annotations
from ._route_approach import verified_prefix
from ._route_input import can_release_input, send_ground_frame

import asyncio
import math
from functools import partial

from ._route_state import CONTROL_RELEASE, ReleaseGeometry

from ._route_state import GroundSweep
from ._movement_intent import FrameIntent, JumpIntent, Steering, SubmissionChecks
from ._parkour_motion import (
    _parkour_lane,
    _parkour_goal_stop,
    _parkour_predict_jump,
    _parkour_top_support,
    _parkour_touchdown,
)


from ._route_motion import (
    LandingRest,
    _GAP_FORWARD_FRAMES,
    _GAP_MIN_TICKS,
    _GAP_SETTLE_FRAMES,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .navigation import NavigationResult
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _REST_SPEED


async def recenter_gap_entry(owner) -> NavigationResult | None:
    """Use the certified entry corridor until its bounded neutral stop."""
    tail, entry, axis, entry_plan, pair, captured, reads = owner.launch.gap_entry_tail
    corridor = owner.launch.gap_side_corridor
    pose = owner.actor.input_position
    if (owner.budget.remaining <= 0 or owner.launch.gap_side_frames >= 12):
        return owner.outcome("budget")
    if (owner.cursor.plan is not entry_plan or owner.cursor.anchor != entry or owner.cursor.route[0] != entry
            or pose is None or owner.actor._foot_cell(pose) != entry
            or (owner.launch.gap_side_frames == 0 and pose is not captured)
            or not owner.travel.use_ground_velocity
            or not owner.actor._standard_ground_motion(owner.world.blocks)
            or owner.surfaces.gap_prediction_stamp() != owner.launch.gap_walk_origin):
        return owner.abandon("unknown", "edge_unavailable")
    px, _, pz = pose
    side_x, side_z = (axis[0], axis[2]) if owner.launch.gap_recenter_leading else (axis[2], -axis[0])
    settled_cells = ({entry} if owner.launch.gap_recenter_leading else
                     {entry, owner.launch.gap_recenter_ahead} if owner.launch.gap_recenter_ahead is not None else
                     {tail, entry})
    delta = (entry[0] + .5 - px) * side_x + (entry[2] + .5 - pz) * side_z
    side_v = owner.motion.velocity[0] * side_x + owner.motion.velocity[2] * side_z
    neutral = (abs(delta) <= .05 and side_v == 0.
               and _walking_footprint(entry[1], px, pz).issubset(settled_cells))
    yaw = math.atan2(-axis[0], axis[2])
    owner.actor._set_facing(owner.actor._rotation[0], math.degrees(yaw))
    directions = (0., 0.) if neutral else owner.actor._ground_target_directions(
        delta * side_x, delta * side_z, yaw)
    if directions is None:
        return owner.abandon("unknown", "edge_unavailable")
    if max(map(abs, directions)) <= .01:
        directions = (0., 0.)
    proposal = None

    def checked_side(origin, target):
        nonlocal proposal
        if (origin is not pose or owner.actor.input_position is not pose
                or owner.cursor.plan is not entry_plan or not owner.dimension_is_current()
                or owner.actor._stop_requested or owner.reports.teleport_pending is not None
                or owner.surfaces.gap_prediction_stamp() != owner.launch.gap_walk_origin
                or not owner.actor._standard_ground_motion(owner.world.blocks)
                or not reads.current):
            raise _StraightWalkUnsafe
        dx, dz = target[0] - origin[0], target[2] - origin[2]
        if abs(dx * side_z - dz * side_x) > 1e-12:
            raise _StraightWalkUnsafe
        owner.surfaces.check_cruise_step(origin, target, corridor=corridor)
        owner.surfaces.check_level_coast(origin, target, stay_in=entry)
        proposal = origin, target

    def commit_side(_tick):
        owner.check_active()
        if proposal is None:
            raise _StraightWalkUnsafe
        checked_side(*proposal)
    coast = GroundSweep("cruise",partial(owner.surfaces.check_cruise_coast, corridor=corridor))
    frame_tick = owner.actor._tick
    try:
        completed_slot = await send_ground_frame(owner,
            directions, FrameIntent(hooks=SubmissionChecks(on_transport_send=commit_side)), checked_side,
            owner.travel.pacing.slot(),
            track_walk=True, release_geometry=ReleaseGeometry(sweep=coast),
        )
    except _StraightWalkUnsafe:
        return owner.abandon("unknown", "edge_unavailable")
    owner.launch.gap_side_frames += 1
    if neutral:
        if (owner.controls.last_ground_release != (frame_tick, owner.launch.gap_walk_origin, entry_plan)
                or proposal is None or owner.actor.input_position is not proposal[1]
                or owner.cursor.plan is not entry_plan
                or owner.surfaces.gap_prediction_stamp() != owner.launch.gap_walk_origin
                or not reads.current
                or any(owner.motion.velocity)):
            return owner.abandon("unknown", "edge_unavailable")
        owner.launch.gap_entry_tail = (tail, entry, axis, entry_plan, pair, owner.actor.input_position, reads)
        if owner.launch.gap_recenter_ahead is not None:
            owner.launch.gap_side_corridor = (entry, owner.launch.gap_recenter_ahead)
            owner.launch.gap_recenter_ahead = None
            owner.launch.gap_recenter_leading = True
            owner.launch.gap_side_frames = 0
        else:
            owner.launch.gap_side_corridor = None
    owner.travel.pacing.book_next(completed_slot)
    await owner.travel.pacing.await_next()
    return None

async def cross_parkour(owner, source, landing):
    lane = _parkour_lane(source, landing)
    assert lane is not None
    runway = lane[:3]
    landing_columns = frozenset({(landing[0], landing[2])})
    dx, dz = lane[1][0] - source[0], lane[1][2] - source[2]
    yaw = math.atan2(-dx, dz)
    heading = math.degrees(yaw)
    level = source[1]
    position = owner.actor.input_position
    if (
        owner.reports.teleport_pending is not None
        or owner.motion.jump_was_pressed
        or not owner.actor._at_standing_height(level, tolerance=0.001)
        or owner.reports.observed_ground is False
        or owner.motion.pending_landing is not None
        or owner.actor._positions.sequence == owner.reports.external_motion_position_sequence
        or not owner.surfaces.at_center(source, position[0], position[2])
        or owner.surfaces.horizontal_speed() >= _REST_SPEED
    ):
        return owner.abandon("unknown", "position_changed")
    # Reserve the full run-up, flight, and coast before driving toward the lip.
    reserved = 34
    if not owner.budget.fits(reserved):
        return owner.outcome("budget")

    sent_tick = sprint_tick = owner.actor._tick
    pose = owner.reports.pose_generation, owner.reports.last_correction_tick, owner.actor.position
    prediction_revision = owner.reports.prediction_pose_revision
    airborne = touched = settled = False
    drive_frames = None
    air_frame = 0
    previous_drive = False
    send_deadline = None
    owner.actor.steer_sprint(True)
    owner.travel.use_ground_velocity = True

    def feet(point):
        return point[0], point[1] - 1.62, point[2]

    def runway_support(point):
        return any(_parkour_top_support(owner.world.blocks, cell, point[0], point[2]) is True for cell in runway)

    def validate(origin, proposal):
        nonlocal touched
        start, end = feet(origin), feet(proposal)
        lateral = (end[0] - source[0] - 0.5) * dz - (end[2] - source[2] - 0.5) * dx
        if abs(lateral) > 0.18:
            raise _StraightWalkUnsafe
        if airborne and not touched and owner.motion.jump.velocity < 0 and end[1] <= level + 0.001:
            end = end[0], start[1] + owner.motion.jump.velocity, end[2]
            contact = _parkour_touchdown(owner.world.blocks, landing, start, end)
            if contact is False or contact is None:
                raise _StraightWalkUnsafe
            touched = True
        elif owner.world.blocks.terrain.flight_clearance(start, end) is not True:
            raise _StraightWalkUnsafe
        if touched:
            if _parkour_top_support(owner.world.blocks, landing, end[0], end[2]) is not True:
                raise _StraightWalkUnsafe
        elif not airborne:
            if not runway_support(end):
                raise _StraightWalkUnsafe
            # Keep sufficient runway to release safely if the jump is declined.
            stop = (
                start[0] + (end[0] - start[0]) / (1 - _GROUND_FRICTION),
                level,
                start[2] + (end[2] - start[2]) / (1 - _GROUND_FRICTION),
            )
            if not runway_support(stop):
                raise _StraightWalkUnsafe
        owner.check_control_budget(send_deadline)

    try:
        while True:
            if (result := owner.interrupted()) is not None:
                return result
            owner.actor._require_follow_reader()
            if (
                pose != (owner.reports.pose_generation, owner.reports.last_correction_tick, owner.actor.position)
                or prediction_revision != owner.reports.prediction_pose_revision
                or owner.reports.teleport_pending is not None
                or owner.actor._tick != sent_tick
            ):
                return owner.abandon("unknown", "position_changed")
            if owner.budget.remaining <= 0:
                return owner.outcome("budget")
            if owner.world.graph.parkour_edge(source, landing) is not True or not owner.actor._parkour_motion(
                owner.world.blocks, sprint_tick
            ):
                return owner.abandon("unknown", "edge_unavailable")
            x, y, z = owner.actor.input_position
            if (
                touched
                and _parkour_goal_stop(
                    owner.world.blocks, landing, feet(owner.actor.input_position), owner.motion.velocity
                )
                is True
            ):
                if owner.actor._sprint_key or owner.actor._sprinting or owner.motion.jump_was_pressed:
                    return owner.abandon("unknown", "edge_unavailable")
                settled = True
                owner.settled_controls()
                owner.actor.finish_landing()
                return None
            jump = False
            if not airborne:
                progress = (x - source[0] - 0.5) * dx + (z - source[2] - 0.5) * dz
                if progress >= 1.90:
                    if (
                        progress > 2.24
                        or owner.surfaces.horizontal_speed() < 0.14
                        or owner.reports.observed_ground is False
                        or not math.isclose(owner.actor._movement_speed, 0.13, abs_tol=1e-6)
                        or not runway_support(owner.actor.input_position)
                    ):
                        return owner.abandon("unknown", "edge_unavailable")
                    launch = (x, float(level), z)
                    for frames in (10, 9, 8, 11, 7):
                        predictions = (
                            _parkour_predict_jump(
                                owner.world.blocks, launch, owner.motion.velocity, yaw, landing, count, speed
                            )
                            for count in (frames, frames + 1)
                            for speed in (0.10, 0.13)
                        )
                        if all(point is not None for point in predictions):
                            drive_frames = frames
                            break
                    if drive_frames is None:
                        return owner.abandon("unknown", "edge_unavailable")
                    jump = airborne = True
            drive = not airborne or air_frame < drive_frames
            if not drive and owner.actor._sprint_key:
                owner.actor.release_sprint_key()
            if drive and owner.budget.remaining < 3:
                return owner.outcome("budget")
            send_deadline = (
                owner.parkour_control_deadline
                if drive or previous_drive or owner.actor._sprinting or owner.motion.jump_was_pressed
                else None
            )
            owner.actor._set_facing(0.0, heading)
            async with owner.control_window(send_deadline):
                submitted_tick = await owner.send_input(FrameIntent(
                                           jump=JumpIntent(jump_pressed=jump, landing_target=(level, landing_columns) if jump else None),
                                           steering=Steering(move_vector=(0.0, float(drive))),
                                           hooks=SubmissionChecks(validate_step=validate, track_controls=True),
                                       ), ground_release=CONTROL_RELEASE)
            previous_drive = drive
            sent_tick = submitted_tick + 1
            air_frame += int(airborne)
            wait_deadline = (
                owner.parkour_control_deadline
                if drive or owner.actor._sprinting or owner.motion.jump_was_pressed
                else None
            )
            async with owner.control_window(wait_deadline):
                await asyncio.sleep(0.05)
    except _StraightWalkUnsafe:
        return owner.abandon("unknown", "edge_unavailable")
    finally:
        if not settled:
            owner.actor.release_sprint_key(preserve=True)
            if airborne:
                owner.travel.use_ground_velocity = False


class GapCrossing:
    """Attempt-local evidence. Only the route budget and input stream survive this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        self.sx, self.sy, self.sz = self.source
        self.lx, _, self.lz = self.landing
        self.dx, self.dz = (self.lx - self.sx) // 2, (self.lz - self.sz) // 2
        self.yaw = math.atan2(-self.dx, self.dz)
        self.heading = math.degrees(self.yaw)
        self.eye_y = self.sy + 1.62
        self.wire_eye_y = float(self.owner.actor.packets.protocol.binding.Vec3(y=self.eye_y).y)
        self.wire_height_step = math.ldexp(1.0, math.frexp(self.wire_eye_y)[1] - 24)
        self.entry_tick = self.owner.actor._tick
        self.jump_tick = None
        self.forward_remaining = 0
        self.rest = LandingRest()
        self.before_alignment = None
        self.launch_stamp = self.descent_floor = None
        self.silent_contact = False
        self.silent_settled_frames = 0
        self.landing_columns = frozenset({(self.lx, self.lz)})

        return await self.drive()

    def in_corridor(self, x, z):
        ox, oz = x - self.sx - 0.5, z - self.sz - 0.5
        progress = ox * self.dx + oz * self.dz
        lateral = ox if self.dz else oz
        return abs(lateral) <= 0.20 and -0.20 <= progress <= 2.20

    def on_landing(self, position):
        return (
            position is not None
            and abs(position[1] - self.eye_y) <= 0.05
            and self.owner.actor._foot_cell(position) == self.landing
            and self.in_corridor(position[0], position[2])
        )

    async def drive(self):
        while True:
            result = self.owner.crossing_interruption(self.entry_tick)
            if result is not None:
                if result == "position_changed":
                    self.owner.travel.use_ground_velocity = True
                return result
            status = self.owner.surfaces.stance_failure(
                self.owner.world.graph.edge(self.source, self.landing), self.owner.actor._standard_ground_motion(self.owner.world.blocks)
            )
            if status is not None:
                return self.owner.abandon(status, "edge_unavailable")
            x, y, z = self.owner.actor.input_position
            if self.jump_tick is None:
                result = await self.prepare_launch(x, y, z)
                if result is not None:
                    return result
                continue
            if not self.in_corridor(x, z) or not self.eye_y - 0.05 <= y <= self.eye_y + 1.30:
                return self.owner.abandon("unreachable", "position_changed")

            grounding = self.owner.reports.server_grounding
            reported = (grounding is not None and grounding[1]
                        and self.owner.actor.position is grounding[2]
                        and self.owner.actor._positions.sequence != self.owner.reports.external_motion_position_sequence
                        and self.jump_tick <= grounding[0] < self.owner.actor._tick)
            if reported and not self.on_landing(grounding[2]):
                return self.owner.abandon("unreachable", "position_changed")
            resting = (reported and self.owner.reports.observed_ground is True
                       and self.owner.motion.jump.floor is None and self.owner.motion.fall_velocity is None
                       and self.on_landing(self.owner.actor.input_position)
                       and self.owner.surfaces.horizontal_speed() < _REST_SPEED)
            self.rest.observe(self.owner.actor.position if resting else None)
            if self.rest.frames >= _GAP_SETTLE_FRAMES:
                self.owner.settled_controls()
                self.owner.travel.use_ground_velocity = True
                return None

            if self.launch_stamp is not None and self.owner.surfaces.gap_prediction_stamp() != self.launch_stamp:
                self.launch_stamp = None

            if self.launch_stamp is not None and self.descent_floor is not None and self.owner.motion.jump.floor is None:
                # The model clamps to the takeoff height even over the gap. The descending
                # frame must have reached the far support before the clamp counts as contact.
                along = (x - self.lx - 0.5) * self.dx + (z - self.lz - 0.5) * self.dz
                self.silent_contact = (
                    y == self.descent_floor and along > -0.5 - _PLAYER_HALF_WIDTH and self.landing in _walking_footprint(self.sy, x, z)
                )
            silent_resting = (
                self.launch_stamp is not None
                and self.silent_contact
                and self.owner.motion.jump.floor is None
                and self.owner.surfaces.horizontal_speed() < _REST_SPEED
                and _walking_footprint(self.sy, x, z) == {self.landing}
            )
            if silent_resting:
                if (
                    self.silent_settled_frames >= _GAP_SETTLE_FRAMES
                    and self.owner.motion.pending_landing is not None
                    and self.owner.motion.pending_landing[0] == self.jump_tick
                ):
                    self.owner.actor.finish_landing()
                    self.owner.settled_controls()
                    return None
            else:
                self.silent_settled_frames = 0

            if self.owner.budget.remaining <= 0:
                return self.owner.outcome("budget")
            # A grounded correction on the bank can precede the last
            # predicted forward frame. Start braking from that actual contact.
            if reported:
                self.forward_remaining = 0
            forward = self.forward_remaining > 0
            if forward:
                self.owner.actor._set_facing(self.owner.actor._rotation[0], self.heading)
            floor = self.owner.motion.jump.floor
            self.descent_floor = (
                floor
                if self.launch_stamp is not None
                and floor is not None
                and y > floor
                and self.owner.motion.jump.tick == self.jump_tick
                and self.owner.motion.jump.velocity < 0
                else None
            )
            await self.owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, float(forward)))))
            if forward:
                self.forward_remaining -= 1
            else:
                self.rest.neutral_sent()
            if not forward and silent_resting:
                self.silent_settled_frames += 1
            await asyncio.sleep(0.05)

    async def prepare_launch(self, x, y, z):
        from_center_x, from_center_z = x - self.sx - 0.5, z - self.sz - 0.5
        if not self.owner.budget.fits(_GAP_MIN_TICKS):
            return self.owner.outcome("budget")
        if (
            self.owner.actor._foot_cell(self.owner.actor.input_position) != self.source
            or not self.owner.actor._at_standing_height(self.sy)
            or self.owner.reports.observed_ground is False
        ):
            return self.owner.abandon("unreachable", "position_changed")
        self.owner.actor._set_facing(self.owner.actor._rotation[0], self.heading)
        still = (
            math.hypot(from_center_x, from_center_z) <= 0.05
            and max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) < _REST_SPEED
        )
        if not still or self.owner.reports.teleport_pending is not None or self.owner.motion.jump_was_pressed:
            directions = (
                (0.0, 0.0)
                if self.owner.reports.teleport_pending is not None or self.owner.motion.jump_was_pressed
                else (self.owner.actor._ground_target_directions(-from_center_x, -from_center_z, self.yaw))
            )
            if directions is None:
                return self.owner.abandon("unreachable", "edge_unavailable")
            if any(directions) or self.owner.motion.velocity[0] or self.owner.motion.velocity[2]:
                self.before_alignment = self.owner.actor.position
            moving = max(map(abs, directions)) > 0.01
            await self.owner.send_input(FrameIntent(steering=Steering(move_vector=directions)), ground_release=CONTROL_RELEASE if moving else None)
            await asyncio.sleep(0.05)
            return None
        # A predicted alignment can settle before BDS corrects the player.
        observed = self.owner.actor.position
        if observed is None or observed is self.before_alignment:
            return self.owner.abandon("unknown", "edge_unavailable")
        # Vanilla can report the adjacent float32 value for the stone surface.
        wire_height_matches = abs(y - self.wire_eye_y) <= self.wire_height_step
        at_rest = self.owner.surfaces.horizontal_speed() == 0.0
        stamp = self.owner.surfaces.gap_prediction_stamp() if wire_height_matches and at_rest else None
        observed_here = (
            abs(observed[1] - self.eye_y) <= 0.05
            and math.hypot(observed[0] - self.sx - 0.5, observed[2] - self.sz - 0.5) <= 0.05
        )
        gap_observed_start = (
            self.owner.travel.walk_origin
            if self.owner.launch.gap_offcenter_origin is None
            else self.owner.launch.gap_offcenter_origin[0][2]
        )
        walked_here = (
            not observed_here
            and stamp is not None
            and stamp == self.owner.launch.gap_walk_origin
            and observed is gap_observed_start
            and y == observed[1]
            and self.owner.launch.gap_side_corridor is None
            and (
                self.owner.launch.gap_entry_tail is None
                or (
                    self.owner.launch.gap_tail_started
                    and self.owner.launch.gap_entry_tail[-1].current
                )
            )
            and self.owner.motion.pending_landing is None
            and self.owner.motion.fall_velocity is None
            and _walking_footprint(self.sy, x, z) == {self.source}
            and verified_prefix(self.owner,self.source, observed, carried=self.owner.launch.gap_offcenter_origin)
        )
        if not (observed_here or walked_here):
            return self.owner.abandon("unknown", "position_changed")
        if y != observed[1] or (self.owner.reports.ground_correction_tick is None and not wire_height_matches):
            return self.owner.abandon("unknown", "edge_unavailable")
        if walked_here or self.owner.actor.input_position == observed:
            self.launch_stamp = stamp
        if walked_here and self.owner.launch.gap_entry_tail is not None:
            _, _, _, entry_plan, pair, _, entry_reads = self.owner.launch.gap_entry_tail
            launch_local = self.owner.actor.input_position

            def commit_offcenter_gap(_tick):
                if (
                    not self.owner.launch.gap_tail_started
                    or self.owner.cursor.plan is not entry_plan
                    or pair != (self.source, self.landing)
                    or self.owner.actor.input_position is not launch_local
                    or self.owner.actor.position is not observed
                    or self.owner.actor._stop_requested
                    or not self.owner.dimension_is_current()
                    or self.owner.reports.teleport_pending is not None
                    or self.owner.motion.unconfirmed_ground_release_tick is not None
                    or self.owner.motion.pending_landing is not None
                    or self.owner.motion.fall_velocity is not None
                    or self.owner.motion.jump.floor is not None
                    or self.owner.motion.jump_was_pressed
                    or self.owner.actor._sprint_key
                    or self.owner.actor._sprinting
                    or self.owner.actor._sneaking
                    or any(self.owner.motion.velocity)
                    or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                    or self.owner.surfaces.gap_prediction_stamp() != stamp
                    or not entry_reads.current
                    or not verified_prefix(self.owner,
                        self.source, observed, carried=self.owner.launch.gap_offcenter_origin
                    )
                    or self.owner.world.graph.edge(self.source, self.landing, allow_ordinary=False) is not True
                ):
                    raise _StraightWalkUnsafe

            check_launch = commit_offcenter_gap
        else:
            launch_local = self.owner.actor.input_position
            launch_plan = self.owner.cursor.plan
            launch_epoch = self.owner.actor._dimension_epoch
            launch_generation = self.owner.reports.pose_generation
            launch_sequence = self.owner.actor._positions.sequence
            launch_revision = self.owner.reports.prediction_pose_revision

            def commit_centered_gap(_tick):
                if (
                    self.owner.cursor.plan is not launch_plan
                    or self.owner.actor.input_position is not launch_local
                    or self.owner.actor.position is not observed
                    or self.owner.actor._dimension_epoch != launch_epoch
                    or self.owner.reports.pose_generation != launch_generation
                    or self.owner.actor._positions.sequence != launch_sequence
                    or self.owner.reports.prediction_pose_revision != launch_revision
                    or not can_release_input(self.owner)
                    or self.owner.actor._stop_requested
                    or self.owner.expired()
                    or self.owner.reports.teleport_pending is not None
                    or self.owner.motion.unconfirmed_ground_release_tick is not None
                    or self.owner.reports.observed_ground is False
                    or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                    or self.owner.world.graph.edge(self.source, self.landing, allow_ordinary=False) is not True
                ):
                    raise _StraightWalkUnsafe

            check_launch = commit_centered_gap
        try:
            self.jump_tick = await self.owner.send_input(FrameIntent(
                                       jump=JumpIntent(jump_pressed=True, landing_target=(self.sy, self.landing_columns)),
                                       steering=Steering(move_vector=(0.0, 1.0)),
                                       hooks=SubmissionChecks(on_transport_send=check_launch),
                                   ), ground_release=CONTROL_RELEASE)
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "edge_unavailable")
        self.owner.travel.use_ground_velocity = True
        self.forward_remaining = _GAP_FORWARD_FRAMES - 1
        await asyncio.sleep(0.05)
        return None
