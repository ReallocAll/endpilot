"""Track boosted launch, support and correction evidence for one ascent."""

from __future__ import annotations

import asyncio
import math

from ._route_state import CONTROL_RELEASE
from ._movement_intent import FrameIntent, JumpIntent, Steering, SubmissionChecks
from ._route_motion import (
    _GAP_SETTLE_FRAMES,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .simulation import (
    _JUMP_BOOST_PER_LEVEL,
    _JUMP_TAKEOFF_SPEED,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
)



class BoostedAscent:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing, boost):
        self.source = source
        self.landing = landing
        self.boost = boost
        sx, sy, sz = self.source
        self.lx, self.ly, self.lz = self.landing
        self.yaw = math.degrees(math.atan2(sx - self.lx, self.lz - sz))
        self.upper_eye = self.ly + 1.62
        self.speed = _JUMP_TAKEOFF_SPEED + _JUMP_BOOST_PER_LEVEL * self.boost
        self.stop_at = self.owner.budget.loop.time() + 2.0
        self.columns = frozenset({(self.lx, self.lz)})
        self.corridor = {(self.lx, self.ly, self.lz), (sx, self.ly, sz)}
        self.flags = self.owner.actor.packets.protocol.binding.ActorFlags

        await asyncio.sleep(0)
        if self.owner.actor._navigation_ascent_boost(self.owner.world.blocks) != self.boost:
            return "edge_unavailable"
        self.pose = self.observable_pose()
        if self.pose is None:
            return self.owner.abandon("unknown", "position_changed")
        result = self.owner.interrupted()
        if result is not None:
            return result
        origin = self.owner.actor.input_position
        if (
            not self.owner.surfaces.at_center(self.source, origin[0], origin[2])
            or self.owner.actor._foot_cell(origin) != self.source
            or self.owner.reports.observed_ground is not True
            or not self.owner.actor._at_standing_height(sy, tolerance=0.005)
            or self.owner.surfaces.horizontal_speed() >= _REST_SPEED
            or self.owner.motion.jump_was_pressed
            or self.owner.motion.fall_velocity is not None
        ):
            return self.owner.abandon("unknown", "position_changed")
        self.launch = self.owner.actor._navigation_ascent_start(self.boost)
        self.frames = self.owner.world.blocks.terrain.boosted_ascent_frames(self.source, self.landing, self.speed, start=self.launch)
        if not self.frames:
            return self.owner.abandon("unknown" if self.frames is None else "unreachable", "edge_unavailable")
        minimum_ticks = len(self.frames) + _GAP_SETTLE_FRAMES
        if not self.owner.budget.fits(minimum_ticks):
            return self.owner.outcome("budget")

        self.revision = self.owner.world.blocks._navigation_revision
        self.launch_tick = self.contact_tick = None
        self.sequence = self.owner.actor._positions.sequence
        self.proposal = origin
        self.silent_launch = (
            self.owner.surfaces.gap_prediction_stamp()
            if origin == self.owner.actor.position and self.owner.surfaces.horizontal_speed() == 0
            else None
        )
        self.silent_contact = False
        self.settled_frames = 0
        self.landed = False
        self.frame = 0

        return await self.drive()

    def observable_pose(self):
        pose = self.owner.actor._ordinary_prediction_pose()
        if (
            pose is None
            or self.owner.reports.teleport_pending is not None
            or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
            or self.owner.actor._sneaking
            or self.owner.actor._sprint_key
            or self.owner.actor._sprinting
            or self.owner.actor._swimming
            or self.owner.actor._gliding_or_crawling()
            or any(
                self.owner.actor._actor_flag(flag) is not False
                for flag in (
                    self.flags.RIDING,
                    self.flags.SWIMMING,
                    self.flags.SLEEPING,
                    self.flags.GLIDING,
                    self.flags.CRAWLING,
                    self.flags.SNEAKING,
                )
            )
        ):
            return None
        return self.owner.reports.pose_generation, pose

    def raised_surface(self, x, z):
        if (
            self.lx - _PLAYER_HALF_WIDTH < x < self.lx + 1 + _PLAYER_HALF_WIDTH
            and self.lz - _PLAYER_HALF_WIDTH < z < self.lz + 1 + _PLAYER_HALF_WIDTH
        ):
            return self.upper_eye
        return None

    def feet(self, eye):
        return eye[0], eye[1] - 1.62, eye[2]

    def evidence_failure(self):
        if self.observable_pose() != self.pose:
            return "unknown", "position_changed"
        current_boost = self.owner.actor._navigation_ascent_boost(self.owner.world.blocks)
        if current_boost != self.boost and (
            current_boost != 0 or self.owner.actor._gap_jump_allowed is None or not self.owner.actor._gap_jump_allowed()
        ):
            return "unknown", "edge_unavailable"
        if self.owner.world.blocks._navigation_revision != self.revision:
            updated = self.owner.world.blocks.terrain.boosted_ascent_frames(self.source, self.landing, self.speed, start=self.launch)
            if updated != self.frames:
                status = "unknown" if updated is None else "unreachable"
                return status, "edge_unavailable"
            self.revision = self.owner.world.blocks._navigation_revision
        return None

    def discard_prediction(self):
        if self.launch_tick is not None:
            if self.owner.motion.jump.tick == self.launch_tick:
                self.owner.actor._finish_jump(keep_momentum=True)
            self.owner.travel.use_ground_velocity = False

    def check_step(self, start_eye, end_eye):
        support = self.owner.world.blocks.terrain.flat_stance(self.landing)
        extra = self.owner.world.blocks.air((self.lx, self.ly - 1, self.lz), layer=1)
        sweep = self.owner.world.blocks.terrain.flight_clearance(self.feet(start_eye), self.feet(end_eye), swept_bounds=True)
        if False in (support, extra, sweep):
            raise _StraightWalkUnsafe("unreachable")
        if None in (support, extra, sweep):
            raise _StraightWalkUnsafe("unknown")
        if (
            not _walking_footprint(self.ly, end_eye[0], end_eye[2]).issubset(self.corridor)
            or self.launch_tick is not None
            and self.owner.motion.jump.floor is None
            and self.raised_surface(end_eye[0], end_eye[2]) is None
        ):
            raise _StraightWalkUnsafe("unreachable")
        self.proposal = end_eye

    async def drive(self):
        try:
            while True:
                if self.launch_tick is not None and (failure := self.evidence_failure()) is not None:
                    self.discard_prediction()
                    return self.owner.abandon(*failure)
                if (result := self.owner.interrupted()) is not None:
                    return result
                if self.owner.actor._positions.sequence != self.sequence:
                    grounding = self.owner.reports.server_grounding
                    if (
                        grounding is None
                        or self.owner.actor.position_observation.source != "CorrectPlayerMovePrediction"
                        or grounding[2] != self.owner.actor.input_position
                    ):
                        self.discard_prediction()
                        return self.owner.abandon("unknown", "position_changed")
                    tick, on_ground, (x, y, z), _ = grounding
                    if (
                        not on_ground
                        or self.contact_tick is None
                        or tick < self.contact_tick
                        or abs(y - self.upper_eye) > 0.005
                        or self.raised_surface(x, z) is None
                        or math.hypot(x - self.proposal[0], z - self.proposal[2]) > 0.15
                    ):
                        self.discard_prediction()
                        return self.owner.abandon("unreachable", "position_changed")
                    self.landed = True
                    self.sequence = self.owner.actor._positions.sequence
                if self.landed and self.owner.actor._foot_cell(self.owner.actor.input_position) == self.landing:
                    self.owner.travel.land(self.ly)
                    return None
                if self.silent_launch is not None and self.owner.surfaces.gap_prediction_stamp() != self.silent_launch:
                    self.silent_launch = None
                x, y, z = self.owner.actor.input_position
                resting = (
                    self.silent_launch is not None
                    and self.silent_contact
                    and self.owner.motion.jump.floor is None
                    and self.owner.motion.fall_velocity is None
                    and y == self.upper_eye
                    and self.owner.surfaces.horizontal_speed() < _REST_SPEED
                    and _walking_footprint(self.ly, x, z) == {self.landing}
                )
                if (
                    resting
                    and self.settled_frames == _GAP_SETTLE_FRAMES
                    and self.owner.motion.pending_landing is not None
                    and self.owner.motion.pending_landing[0] == self.launch_tick
                ):
                    self.owner.actor.finish_landing()
                    self.owner.travel.land(self.ly)
                    self.owner.settled_controls()
                    return None
                if self.owner.budget.remaining <= 0 or self.owner.budget.loop.time() >= self.stop_at:
                    return self.owner.outcome("budget")

                jump = self.launch_tick is None
                forward = not self.landed and self.frame < len(self.frames) and self.frames[self.frame]
                descending = (
                    self.launch_tick is not None
                    and self.owner.motion.jump.tick == self.launch_tick
                    and self.owner.motion.jump.velocity < 0
                )
                self.owner.actor._set_facing(self.owner.actor._rotation[0], self.yaw)
                tick = await self.owner.send_input(FrameIntent(
                                 jump=JumpIntent(
                        jump_pressed=jump, jump_surface=self.raised_surface if jump else None,
                        landing_target=(self.ly, self.columns) if jump else None,
                        ascent_takeoff_speed=self.speed if jump else None,
                    ),
                                 steering=Steering(move_vector=(0.0, float(forward))),
                                 hooks=SubmissionChecks(validate_step=self.check_step),
                             ), count_motion=not jump and bool(forward), ground_release=CONTROL_RELEASE if jump else None)
                self.frame += 1
                if jump:
                    self.launch_tick = tick
                    self.owner.launched_ascent(self.source,self.landing)
                if descending and self.raised_surface(self.proposal[0], self.proposal[2]) is not None:
                    if self.contact_tick is None and abs(self.proposal[1] - self.upper_eye) <= 0.15:
                        self.contact_tick = tick
                    if (
                        self.proposal[1] == self.upper_eye
                        and self.owner.actor.input_position is self.proposal
                        and self.owner.motion.jump.floor is None
                    ):
                        self.silent_contact = True
                self.settled_frames = self.settled_frames + 1 if resting and not forward else 0
                await asyncio.sleep(0.05)
        except _StraightWalkUnsafe as error:
            self.discard_prediction()
            return self.owner.abandon(str(error), "edge_unavailable")
        except asyncio.CancelledError:
            if self.launch_tick is not None and (
                self.owner.actor._positions.sequence != self.sequence or self.evidence_failure() is not None
            ):
                self.discard_prediction()
            raise
