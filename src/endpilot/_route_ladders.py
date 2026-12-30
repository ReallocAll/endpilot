"""Climb, descend and transfer from ladders with live attachment checks."""

from __future__ import annotations
from .navigation_terrain_facts import footprint_cells
from ._route_approach import verified_prefix

import asyncio
import math
from dataclasses import replace
from functools import partial
from itertools import islice

from ._route_state import CONTROL_RELEASE

from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, MotionOverride, Steering, SubmissionChecks


from ._route_motion import (
    LandingRest,
    _LADDER_NEUTRAL_FRAMES,
    _LADDER_RELEASE_PROGRESS,
    _LADDER_SETTLE_DISTANCE,
    _LADDER_SETTLE_FRAMES,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .navigation import _LADDER_APPROACH, _LADDER_STRIDE
from ._navigation_goals import _ladder_platform_geometry, _ladder_platform_jump
from .simulation import (
    _AIR_FRICTION,
    _GROUND_FRICTION,
    _PLAYER_HALF_WIDTH,
    _REST_SPEED,
    PlayerSimulationControls,
    PlayerSimulationState,
    _capture_terrain,
    _clip_ladder_step,
    _collision_pose,
    _feet_support,
    _horizontal_delta,
    _horizontal_velocity,
    _jump_step,
    _manual_acceleration,
    simulate_player_step,
)


class LadderClimb:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        sx, self.sy, sz = self.source
        lx, self.ly, lz = self.landing
        self.dx, self.dz = (lx - sx) // _LADDER_STRIDE, (lz - sz) // _LADDER_STRIDE
        self.ladder_x, self.ladder_z = sx + _LADDER_APPROACH * self.dx, sz + _LADDER_APPROACH * self.dz
        self.heading = math.degrees(math.atan2(-self.dx, self.dz))
        self.bottom_eye, self.top_eye = self.sy + 1.62, self.ly + 1.62
        self.wire_eye = float(self.owner.actor.packets.protocol.binding.Vec3(y=self.bottom_eye).y)
        self.wire_step = math.ldexp(1.0, math.frexp(self.wire_eye)[1] - 24)
        wire_top = float(self.owner.actor.packets.protocol.binding.Vec3(y=self.top_eye).y)
        self.deck_eye = wire_top - math.ldexp(1.0, math.frexp(wire_top)[1] - 24)
        self.forward_limit = 38 + 5 * (self.ly - self.sy)
        self.entry_tick = self.owner.actor._tick
        self.deck = ()
        self.first_tick = self.last_forward_tick = self.brake_tick = self.rise_tick = self.crest_tick = None
        self.grounded_at = None
        self.grounded_tick = None
        self.fall_sample = self.fall_velocity = None
        self.departed = False
        self.forward_frames = self.neutral_frames = 0
        self.rest = LandingRest()

        return await self.drive()

    def progress(self, position):
        return (position[0] - self.ladder_x - 0.5) * self.dx + (position[2] - self.ladder_z - 0.5) * self.dz

    def in_lane(self, position):
        lateral = position[0] - self.ladder_x - 0.5 if self.dz else position[2] - self.ladder_z - 0.5
        return (
            abs(lateral) <= 0.20
            and -_LADDER_APPROACH - 0.20 <= self.progress(position) <= len(self.deck) + 0.5 - _PLAYER_HALF_WIDTH
        )

    def over_deck(self, position):
        return position is not None and self.in_lane(position) and self.progress(position) >= 0.5 + _PLAYER_HALF_WIDTH

    def on_deck(self, position):
        return self.over_deck(position) and abs(position[1] - self.top_eye) <= 0.05

    def in_travel(self, position):
        return self.in_lane(position) and self.bottom_eye - 0.05 <= position[1] <= self.top_eye + 0.35

    def check_step(self, _origin, proposal):
        if not self.in_travel(proposal):
            raise _StraightWalkUnsafe

    def deck_height(self, height, x, z):
        if not self.over_deck((x, height, z)):
            raise _StraightWalkUnsafe
        return height

    def forget_ground(self):
        self.grounded_at = self.grounded_tick = None
        self.rest.observe(None)

    def observe_climb(self, tick, on_ground, position, vertical_delta):
        if self.first_tick is None or (tick is not None and tick < self.first_tick):
            return
        along = self.progress(position)
        # The verified backing begins half a block past the ladder's center.
        # Only the observed footing may establish that the player cleared it.
        if not self.in_travel(position) or (along > 0.5 - _PLAYER_HALF_WIDTH and position[1] < self.deck_eye):
            self.departed = True
            return
        if self.crest_tick is not None and position[1] < self.top_eye - 0.05:
            self.rise_tick = self.crest_tick = None
            self.forget_ground()
        if tick is None:
            # A position report can invalidate a landing, but cannot confirm it.
            if on_ground and not self.on_deck(position):
                self.rise_tick = self.crest_tick = None
            anchor = self.rest.anchor or self.grounded_at
            if anchor is not None and (
                on_ground is False or not self.on_deck(position) or math.dist(position, anchor) > _LADDER_SETTLE_DISTANCE
            ):
                self.forget_ground()
            return
        if on_ground:
            if self.rise_tick is not None and not self.on_deck(position):
                self.departed = True
            if (
                self.rise_tick is not None
                and tick > (self.crest_tick if self.crest_tick is not None else self.rise_tick)
                and self.on_deck(position)
            ):
                if self.rest.anchor is not None and math.dist(position, self.rest.anchor) > _LADDER_SETTLE_DISTANCE:
                    self.forget_ground()
                self.grounded_at, self.grounded_tick = position, tick
            else:
                self.forget_ground()
        else:
            self.forget_ground()
            if abs(along) <= 0.20:
                if self.rise_tick is None and vertical_delta > 0 and self.bottom_eye + 0.05 < position[1] < self.top_eye - 0.05:
                    self.rise_tick = tick
                elif self.rise_tick is not None and position[1] >= self.top_eye - 0.05:
                    # A correction near the crest can arrive on either side of the peak.
                    self.crest_tick = tick

    async def drive(self):
        with self.owner.actor.route_signals.track_position(self.observe_climb):
            while True:
                result = self.owner.crossing_interruption(self.entry_tick)
                if result is not None:
                    if result == "position_changed":
                        self.owner.travel.use_ground_velocity = True
                    return result
                if self.departed:
                    return self.owner.abandon("unreachable", "position_changed")
                status = self.owner.surfaces.stance_failure(
                    self.owner.world.graph.ladder_edge(self.source, self.landing), self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                )
                if status is not None:
                    return self.owner.abandon(status, "edge_unavailable")
                self.deck = self.owner.world.graph.ladder_deck(self.landing, self.dx, self.dz)
                predicted = self.owner.actor.input_position
                x, y, z = predicted
                if self.first_tick is None:
                    reserved = self.forward_limit + _LADDER_NEUTRAL_FRAMES
                    if not self.owner.budget.fits(reserved):
                        return self.owner.outcome("budget")
                    observed = self.owner.actor.position
                    if (
                        not self.owner.actor._at_standing_height(self.sy)
                        or self.owner.reports.observed_ground is False
                        or observed is None
                        or not self.owner.surfaces.at_center(self.source, x, z)
                        or (
                            not self.owner.surfaces.at_center(self.source, observed[0], observed[2])
                            and not verified_prefix(self.owner,self.source, observed)
                        )
                        or max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) >= _REST_SPEED
                        or y != observed[1]
                        or (
                            self.owner.reports.ground_correction_tick is None
                            and abs(y - self.wire_eye) > self.wire_step
                            # A 2259 Respawn eye coordinate can differ from the plane's
                            # rounded wire height by several ULPs. Accept only the existing
                            # independently proved, stationary dry origin; do not infer ground.
                            and not (
                                self.owner.world.blocks._protocol == 2259
                                and self.owner.actor._settled_unreported_descent_origin(self.owner.world.blocks, self.source)
                            )
                        )
                    ):
                        return self.owner.abandon("unknown", "edge_unavailable")
                    if self.owner.reports.teleport_pending is not None or self.owner.motion.jump_was_pressed:
                        await self.owner.send_input(FrameIntent())
                        await asyncio.sleep(0.05)
                        continue
                    self.first_tick = self.owner.actor._tick
                    self.owner.travel.use_ground_velocity = False
                elif not self.in_travel(predicted):
                    return self.owner.abandon("unreachable", "position_changed")

                # The last forward frame's landing may arrive on either side of the first neutral send.
                confirmed_deck = (
                    self.grounded_tick is not None
                    and self.last_forward_tick is not None
                    and self.grounded_tick >= self.last_forward_tick
                    and self.owner.reports.observed_ground is True
                    and self.on_deck(self.owner.actor.position)
                    and self.on_deck(predicted)
                )
                observed_landing = self.brake_tick is not None and confirmed_deck
                projected_landing = (
                    self.fall_sample is not None
                    and self.owner.reports.server_grounding is self.fall_sample
                    and self.owner.actor.position is self.fall_sample[2]
                    and self.owner.reports.observed_ground is False
                    and self.crest_tick is not None
                    and y == self.top_eye
                    and self.over_deck(predicted)
                )
                if observed_landing or projected_landing:
                    if self.rest.anchor is None:
                        self.rest.observe(self.owner.actor.position)
                    if self.rest.frames >= _LADDER_SETTLE_FRAMES and self.owner.surfaces.horizontal_speed() < _REST_SPEED:
                        if projected_landing:
                            # Keep the server's correction intact. Only this
                            # action can walk on the verified collision plane.
                            self.owner.travel.ladder_deck = (self.ly, self.deck, self.fall_sample, self.owner.reports.pose_generation, None)
                            self.owner.actor.finish_landing()
                        self.owner.travel.land(self.ly)
                        self.owner.settled_controls()
                        return None
                else:
                    self.rest.observe(None)
                if self.owner.budget.remaining <= 0:
                    return self.owner.outcome("budget")
                if self.neutral_frames >= _LADDER_NEUTRAL_FRAMES:
                    return self.owner.abandon("unknown", "edge_unavailable")

                forward = (
                    self.brake_tick is None
                    and not confirmed_deck
                    and self.forward_frames < self.forward_limit
                    and self.progress(predicted) < _LADDER_RELEASE_PROGRESS
                )
                if forward and y >= self.deck_eye:
                    # Reserve the full footprint after this frame and a neutral coast.
                    grounded = self.owner.reports.observed_ground is not False
                    drag = _GROUND_FRICTION if grounded else _AIR_FRICTION
                    speed = max(0.0, self.owner.motion.velocity[0] * self.dx + self.owner.motion.velocity[2] * self.dz)
                    speed += _manual_acceleration(self.owner.actor._movement_speed, grounded, False)
                    coast = speed / (1 - drag)
                    forward = self.progress(predicted) + coast <= len(self.deck) + 0.5 - _PLAYER_HALF_WIDTH
                if forward:
                    self.owner.actor._set_facing(0.0, self.heading)
                elif self.brake_tick is None:
                    self.brake_tick = self.owner.actor._tick
                walk_height = None
                ground = self.owner.reports.server_grounding
                if (
                    not forward
                    and self.crest_tick is not None
                    and ground is not None
                    and ground[0] >= self.brake_tick
                    and ground[0] > self.crest_tick
                    and not ground[1]
                    and self.owner.reports.observed_ground is False
                    and ground[2] is self.owner.actor.position
                    and ground[2][1] > self.top_eye
                    and ground[3][1] < 0
                    and self.over_deck(self.owner.actor.position)
                    and y > self.top_eye
                    and self.over_deck(predicted)
                ):
                    if self.fall_sample is not ground:
                        self.fall_sample, self.fall_velocity = ground, ground[3][1]
                    # Finish the observed fall onto the checked deck. The
                    # proposal does not replace the grounded correction.
                    height, self.fall_velocity = _jump_step(y, self.top_eye, self.fall_velocity)
                    walk_height = partial(self.deck_height, height)
                # Ordinary forward input uses the corrected horizontal velocity.
                try:
                    tick = await self.owner.send_input(FrameIntent(
                                     jump=JumpIntent(
                            landing_target=(self.ly, frozenset(((x, z) for x, _, z in self.deck))) if self.forward_frames == 0 else None,
                        ),
                                     steering=Steering(move_vector=(0.0, float(forward))),
                                     ground=GroundConstraints(walk_height=walk_height),
                                     hooks=SubmissionChecks(validate_step=self.check_step),
                                 ), ground_release=CONTROL_RELEASE if forward else None)
                except _StraightWalkUnsafe:
                    return self.owner.abandon("unreachable", "position_changed")
                if forward:
                    self.last_forward_tick = tick
                    self.forward_frames += 1
                else:
                    self.neutral_frames += 1
                    if self.neutral_frames >= 2:
                        self.owner.settled_controls()
                    self.rest.neutral_sent()
                await asyncio.sleep(0.05)


class LadderPlatform:
    """Attempt-local evidence. Only the route budget and input stream survive this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        platform = _ladder_platform_geometry(self.source, self.landing)
        self.ladder = platform.ladder
        self.rx, self.top, self.rz = platform.hatch
        self.low = platform.lower[1]
        self.ascending = self.source == platform.lower
        self.entry_cells = (self.source, (self.rx, self.source[1], self.rz))
        self.rise_yaw = math.degrees(math.atan2(-self.ladder.dx, self.ladder.dz))
        self.side_yaw = platform.exit_yaw
        self.phase = "climb" if self.ascending else "entry"
        self.frames = 38 + 6 * (self.top - self.low) + 32
        if not self.owner.budget.fits(self.frames):
            return self.owner.outcome("budget")
        if (
            self.owner.reports.observed_ground is False
            or not self.owner.actor._at_standing_height(self.source[1], tolerance=0.001)
            or not self.owner.surfaces.at_center(self.source, *self.owner.actor.input_position[::2])
            or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
        ):
            return self.owner.abandon("unknown", "position_changed")
        self.flags = self.owner.actor.packets.protocol.binding.ActorFlags
        self.generation = self.owner.reports.pose_generation
        self.pose_revision = self.owner.reports.prediction_pose_revision
        self.terrain_revision = self.owner.world.blocks._navigation_revision
        self.source_position = self.owner.actor.position
        self.first_tick = self.owner.actor._tick
        self.observed = self.rising = None
        self.downward_rate = 0.0
        self.falling = 0.0
        self.stable = 0
        self.platform_neutral = 0
        self.simulation = None
        self.launched = self.completed = False

        return await self.drive()

    def in_shaft(self, feet):
        return abs(feet[0] - self.rx - 0.5) <= 0.20 and abs(feet[2] - self.rz - 0.5) <= 0.20

    def entry_sweep(self, x, z, dx=0.0, dz=0.0):
        return all(
            cell in self.entry_cells and self.owner.world.graph.in_bounds(cell)
            for cell in footprint_cells(x, self.source[1], z, dx, dz)
        )

    def supports(self, terrain, feet, level):
        body = terrain.body(feet)
        boxes = terrain.boxes(body)
        x0, y0, z0, x1, y1, z1 = body
        inset = (x0 + 0.00003, y0, z0 + 0.00003, x1 - 0.00003, y1, z1 - 0.00003)
        return boxes is not None and _feet_support(inset, boxes, 0.00003) == level

    def exit_directions(self, feet, yaw):
        return self.owner.actor._ground_target_directions(
            self.landing[0] + 0.5 - feet[0], self.landing[2] + 0.5 - feet[2], math.radians(yaw)
        )

    async def drive(self):
        try:
            for _ in range(self.frames):
                result = self.owner.interrupted()
                if result is not None:
                    return result
                if (
                    self.owner.reports.pose_generation != self.generation
                    or self.owner.reports.prediction_pose_revision != self.pose_revision
                    or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                    or self.owner.actor._actor_flag(self.flags.SNEAKING)
                    or self.owner.actor._actor_flag(self.flags.USINGITEM)
                    or self.owner.reports.teleport_pending is not None
                    and self.owner.actor._tick != self.first_tick
                ):
                    return self.owner.abandon("unknown", "position_changed")
                terrain_changed = self.terrain_revision != self.owner.world.blocks._navigation_revision
                if terrain_changed:
                    if self.owner.world.graph.ladder_platform_edge(self.source, self.landing) is not True:
                        return self.owner.abandon("unknown", "edge_unavailable")
                    self.terrain_revision = self.owner.world.blocks._navigation_revision

                x, eye, z = self.owner.actor.input_position
                feet = (x, eye - 1.62, z)
                terrain = _capture_terrain(self.owner.world.blocks, feet, ladder=True)
                if (feet := _collision_pose(terrain, feet)) is None:
                    return self.owner.abandon("unknown", "edge_unavailable")
                x, y, z = feet
                new_report = self.owner.actor.position is not self.source_position
                failure = self.reconcile(terrain, feet, terrain_changed, new_report)
                if failure is not None:
                    return failure

                # The top of the ladder has only a narrow overlap with the feet.
                # Release and finish the real crest's fall before using it as a launch.
                if self.phase in ("crest", "lower"):
                    level = self.top if self.phase == "crest" else self.low
                    vx, _, vz = self.observed[3]
                    coast_x, coast_z = (v / (1 - _AIR_FRICTION) for v in (vx, vz))
                    final = (
                        abs(y - level) <= 0.00003
                        and self.in_shaft(feet)
                        and all(self.supports(terrain, (a, y, b), level) for a in (x, x + coast_x) for b in (z, z + coast_z))
                    )
                    self.stable = self.stable + 1 if final and self.owner.surfaces.horizontal_speed() < _REST_SPEED else 0
                    if self.stable >= 3 and self.observed is self.owner.reports.server_grounding and self.observed[2] is self.owner.actor.position:
                        if self.phase == "crest":
                            self.phase = "jump"
                        elif self.observed[1] or self.downward_rate < 0:
                            self.phase = "exit"
                        self.simulation = PlayerSimulationState(
                            (x, float(level), z), (0.0, 0.0, 0.0), True, self.side_yaw if self.ascending else self.rise_yaw, terrain
                        )

                directions = (0.0, 0.0)
                jumping = False
                if self.phase in ("jump", "exit"):
                    yaw = self.side_yaw if self.ascending else self.rise_yaw
                    jumping = self.ascending and not self.launched
                    if new_report and (self.launched or self.phase == "exit"):
                        _, report_floor, _, (vx, vy, vz) = self.observed
                        contact = self.landing[1] if report_floor else y
                        self.simulation = PlayerSimulationState(
                            (x, contact, z), (vx, 0.0 if report_floor else vy, vz), report_floor, yaw, terrain
                        )
                        if (
                            self.phase == "jump"
                            and not report_floor
                            and _ladder_platform_jump(
                                self.simulation,
                                self.landing,
                                launch=False,
                            )
                            is not True
                        ):
                            return self.owner.abandon("unknown", "position_changed")
                    at_landing = (
                        self.simulation.on_ground
                        and abs(y - self.landing[1]) <= 0.00003
                        and self.owner.surfaces.horizontal_speed() < _REST_SPEED
                        and self.owner.surfaces.at_center(self.landing, x, z)
                        and not jumping
                    )
                    if at_landing and self.platform_neutral >= 2:
                        footprint = _walking_footprint(self.landing[1], x, z)
                        if footprint != {self.landing} or not self.owner.world.blocks.terrain.cruise_stance(self.landing):
                            return self.owner.abandon("unknown", "edge_unavailable")
                        if self.owner.reports.observed_ground is not True:
                            if (
                                self.observed is None
                                or self.observed is not self.owner.reports.server_grounding
                                or self.observed[2] is not self.owner.actor.position
                            ):
                                return self.owner.abandon("unknown", "position_changed")
                            deck = [self.landing]
                            for cell in islice(self.owner.cursor.route, 1, None):
                                if (
                                    cell[1] != self.landing[1]
                                    or not self.owner.world.blocks.terrain.cruise_stance(cell)
                                    or sum(abs(a - b) for a, b in zip(cell, deck[-1])) != 1
                                ):
                                    break
                                deck.append(cell)
                            floor = self.owner.world.blocks.observed_block((self.landing[0], self.landing[1] - 1, self.landing[2]))

                            def still_supported():
                                return (
                                    self.owner.reports.prediction_pose_revision == self.pose_revision
                                    and self.owner.world.blocks.observed_block((self.landing[0], self.landing[1] - 1, self.landing[2]))
                                    == floor
                                )

                            self.owner.travel.ladder_deck = (self.landing[1], deck, self.observed, self.generation, still_supported)
                        self.owner.travel.land(self.landing[1])
                        self.owner.settled_controls()
                        self.completed = True
                        return None
                    if at_landing:
                        self.platform_neutral += 1
                    else:
                        self.platform_neutral = 0
                    if not self.simulation.on_ground or jumping:
                        directions = (0.0, 0.65)
                    elif not at_landing:
                        directions = self.exit_directions(feet, yaw)
                    if directions is None:
                        return self.owner.abandon("unknown", "edge_unavailable")
                    self.simulation = simulate_player_step(self.simulation, PlayerSimulationControls(*directions, jump=jumping, yaw=yaw))
                    if self.simulation is None or self.simulation.feet_position[1] < (self.top if self.ascending else self.low) - 0.001:
                        return self.owner.abandon("unknown", "edge_unavailable")
                    end = self.simulation.feet_position
                    velocity = self.simulation.velocity
                else:
                    yaw, dy = self.rise_yaw, 0.0
                    if self.phase == "climb":
                        directions = (0.0, 1.0)
                    elif self.phase == "entry":
                        yaw = self.side_yaw + 180.0
                        along = (self.rx + 0.5 - x) * (self.rx - self.source[0]) + (self.rz + 0.5 - z) * (self.rz - self.source[2])
                        coast = self.owner.motion.velocity[0] * (self.rx - self.source[0]) + self.owner.motion.velocity[2] * (self.rz - self.source[2])
                        if along - coast / (1 - _GROUND_FRICTION) > 0.07:
                            directions = (0.0, 0.4)
                    elif self.phase == "crest" and y > self.top:
                        height, self.falling = _jump_step(y, self.top, self.falling)
                        dy = min(self.top + 0.40, height) - y
                    elif self.phase == "lower" and self.low < y < self.low + 1 and self.downward_rate < 0:
                        dy = max(self.low, y + self.downward_rate) - y
                    grounded = self.owner.reports.observed_ground is not False
                    accel = _manual_acceleration(self.owner.actor._movement_speed, grounded, False)
                    dx, dz = _horizontal_delta(*directions, math.radians(yaw), accel, 1.0)
                    dx += self.owner.motion.velocity[0]
                    dz += self.owner.motion.velocity[2]
                    end = _clip_ladder_step(terrain, feet, (dx, dy, dz))
                    if end is None:
                        return self.owner.abandon("unknown", "edge_unavailable")
                    if self.phase == "entry":
                        drag = _GROUND_FRICTION if grounded else _AIR_FRICTION
                        if not self.entry_sweep(x, z, (end[0] - x) / (1 - drag), (end[2] - z) / (1 - drag)):
                            return self.owner.abandon("unknown", "position_changed")
                    vx, vz = _horizontal_velocity(
                        dx if abs(end[0] - x - dx) < 1e-8 else 0.0, dz if abs(end[2] - z - dz) < 1e-8 else 0.0, grounded
                    )
                    velocity = vx, end[1] - y, vz

                if self.owner.budget.remaining <= 0:
                    return self.owner.outcome("budget")
                self.owner.actor._set_facing(0.0, yaw)
                await self.owner.send_input(FrameIntent(
                          jump=JumpIntent(jump_pressed=jumping),
                          override=MotionOverride(collision_motion=((end[0], end[1] + 1.62, end[2]), velocity)),
                          steering=Steering(move_vector=directions),
                      ), count_motion=bool(any(directions)), ground_release=CONTROL_RELEASE if jumping or any(directions) else None)
                self.launched |= jumping
                await asyncio.sleep(0.05)
            return self.owner.abandon("unknown", "edge_unavailable")
        finally:
            self.owner.actor._finish_jump(keep_momentum=True)
            if not self.completed:
                # Cancel or release without a coast from a stale shaft pose.
                self.owner.travel.use_ground_velocity = False

    def reconcile(self, terrain, feet, terrain_changed, new_report):
        x, y, z = feet
        if self.phase == "climb":
            lateral, forward = self.ladder.offsets(x, z)
            if (
                abs(lateral) > 0.20
                or not 0.5 - _LADDER_APPROACH - 0.20 <= forward <= 0.65
                or not self.low - 0.001 <= y <= self.top + 0.40
                or y > self.low + 0.05
                and not self.in_shaft(feet)
            ):
                return self.owner.abandon("unknown", "position_changed")
        if terrain_changed and self.simulation is not None:
            self.simulation = replace(self.simulation, _terrain=terrain)
        if new_report:
            report = self.owner.reports.server_grounding
            if report is None or report[2] is not self.owner.actor.position or report[0] < self.first_tick:
                return self.owner.abandon("unknown", "position_changed")
            self.source_position = self.owner.actor.position
            if self.phase in ("climb", "crest") and self.in_shaft(feet):
                if self.rising is not None and self.observed is not None and y < min(self.top, self.observed[2][1] - 1.62) - 0.05:
                    return self.owner.abandon("unknown", "position_changed")
                if not report[1] and self.low + 0.02 < y < self.top and report[3][1] > 0.10:
                    if self.rising is None:
                        self.rising = y
                if self.rising is not None and self.top - 0.001 <= y <= self.top + 0.40:
                    self.phase, self.falling = "crest", report[3][1]
                    self.stable = 0
                elif self.phase == "crest":
                    return self.owner.abandon("unknown", "position_changed")
            elif self.phase in ("entry", "lower") and y < self.source[1] - 0.05:
                if not self.in_shaft(feet) or y < self.low - 0.001:
                    return self.owner.abandon("unknown", "position_changed")
                if self.observed is not None and self.observed[2][1] - report[2][1] > 0.05:
                    self.downward_rate = (report[2][1] - self.observed[2][1]) / (report[0] - self.observed[0])
                elif self.phase == "lower" and self.observed is not None and y > self.observed[2][1] - 1.62 + 0.05:
                    return self.owner.abandon("unknown", "position_changed")
                self.phase = "lower"
                self.stable = 0
            elif self.phase in ("jump", "exit"):
                if self.simulation is None or math.dist(feet, self.simulation.feet_position) > 0.30:
                    return self.owner.abandon("unknown", "position_changed")
                if report[1] and (abs(y - self.landing[1]) > 0.05 or not self.supports(terrain, feet, self.landing[1])):
                    return self.owner.abandon("unknown", "position_changed")
            elif self.phase in ("crest", "lower"):
                return self.owner.abandon("unknown", "position_changed")
            self.observed = report
        if self.phase == "entry" and (abs(y - self.source[1]) > 0.05 or not self.entry_sweep(x, z)):
            return self.owner.abandon("unknown", "position_changed")
