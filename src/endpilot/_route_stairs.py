"""Traverse treads, stairs and lower slabs with per-frame clearance checks."""

from __future__ import annotations
from ._route_approach import verified_prefix
from ._route_input import can_release_input

import asyncio
import math

from ._route_state import CONTROL_RELEASE

from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks


from ._route_motion import (
    LandingRest,
    _LOWER_SLAB_MIN_TICKS,
    _LOWER_SLAB_NEUTRAL_LIMIT,
    _LOWER_SLAB_SETTLE_FRAMES,
    _LowerSlabDeparture,
)
from .simulation import _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _REST_SPEED
from .stair_motion import (
    _GRASS_PATH_DROP,
    is_stair_ascent,
    stair_height,
    tread_direct,
)


def tread_run(owner, source, route, *, traversal=False, whole=False):
    """A proved axial support cluster, optionally including its dry full-block runway."""
    first = route[0]
    dx, dz = first[0]-source[0], first[2]-source[2]
    direction = ((dx>0)-(dx<0),(dz>0)-(dz<0))
    fallback = ([], ()) if whole else ([first], ())
    if not (abs(dx)+abs(dz)==1 or is_stair_ascent(source,first)):
        return fallback
    run, platforms, pending = [], [], []
    last_tread = 0
    descends = False
    landing = source
    graph = owner.world.graph
    if whole and not traversal and graph.tread_kind(source) is None:
        # An ordinary runway alone cannot form a tread cluster. Look for
        # a transition before probing collision along every approach edge.
        x, y, z = source
        for cell in route:
            if cell[1] != y:
                break
            x, z = x + direction[0], z + direction[1]
            if cell != (x, y, z):
                return fallback
            if graph.tread_kind(cell) is not None:
                break
        else:
            return fallback
    for following in route:
        dx, dz = following[0]-landing[0], following[2]-landing[2]
        span = abs(dx)+abs(dz)
        stair = is_stair_ascent(landing,following)
        if ((dx,dz)!=(direction[0]*span,direction[1]*span)
                or span != 1 and not (stair and (whole or not run))
                or (run or whole) and graph.edge(landing,following) is not True):
            break
        if whole and (graph.is_door(following) or any(plate==following for plate,_ in graph.rules.pressure_passages)):
            break
        continues = (owner.edges.traverses(landing,following) if traversal else graph.uses_tread(landing,following))
        if (not run and not whole) or continues or whole and stair:
            if following[1] < landing[1]:
                if platforms or pending:
                    break
                descends = True
            platforms.extend(pending)
            pending.clear()
            last_tread = len(run)+1
        elif (not descends and following[1]==landing[1]
                and owner.world.blocks.terrain.cruise_stance(landing)
                and owner.world.blocks.terrain.cruise_stance(following)):
            if not pending:
                pending.append(landing)
            pending.append(following)
        else:
            break
        run.append(following)
        landing = following
    if not last_tread:
        return fallback
    if whole:
        # A level, dry tail is ordinary support, not a new transition.
        # Do not combine a later drop across a platform with this sweep.
        platforms.extend(pending)
    else:
        del run[last_tread:]
    if len(run)>1:
        x, _, z = owner.actor.input_position
        height = owner.surfaces.tread_contact(traversal=traversal)
        if height is False or height is None:
            return fallback
        origin = (x,height,z)
        direct = (graph.traversal_edge(source,run[-1],feet=origin) if traversal else
                  tread_direct(owner.world.blocks,origin,run[-1],axis_orders=bool(platforms)))
        if direct is not True:
            return fallback
    return run, tuple(platforms)

async def descend_stair(owner, source, landing):
    sx, sz = source[0] + 0.5, source[2] + 0.5
    span = abs(landing[0] - source[0]) + abs(landing[2] - source[2])
    dx, dz = (landing[0] - source[0]) / span, (landing[2] - source[2]) / span
    x, y, z = owner.actor.input_position
    if (
        not owner.surfaces.reached_cell(source, x, z)
        or not owner.actor._at_standing_height(source[1], tolerance=0.005)
        or owner.reports.observed_ground is not True
        or owner.reports.teleport_pending is not None
    ):
        return owner.abandon("unknown", "position_changed")
    owner.actor._set_facing(0.0, math.degrees(math.atan2(-dx, dz)))
    first_tick = owner.actor._tick
    braking = False
    limited_thrust = False
    start_progress = (x - sx) * dx + (z - sz) * dz
    weak_frames = max(0, 8 - math.ceil(1.5 * max(0.0, start_progress) / 0.065))
    for _ in range(40 if span == 3 else 30):
        if (stop := owner.interrupted()) is not None:
            return stop
        safe = owner.world.graph.edge(source, landing)
        if safe is not True or not owner.actor._standard_ground_motion(owner.world.blocks):
            return owner.abandon("unknown" if safe is None else "unreachable", "edge_unavailable")
        x, y, z = owner.actor.input_position
        along = (x - sx) * dx + (z - sz) * dz
        across = (x - sx) * dz - (z - sz) * dx
        if owner.reports.teleport_pending is not None or abs(across) > 0.10 or not -0.12 <= along <= span + 0.48:
            return owner.abandon("unknown", "position_changed")
        ground = owner.reports.server_grounding
        if ground is not None:
            tick, grounded, (gx, gy, gz), _ = ground
            if (
                tick >= first_tick
                and grounded
                and owner.reports.observed_ground is True
                and owner.actor._foot_cell((gx, gy, gz)) == landing
                and abs(gy - landing[1] - 1.62) < 0.005
                and owner.actor._at_standing_height(landing[1], tolerance=0.005)
            ):
                braking = True
                if owner.surfaces.horizontal_speed() < _REST_SPEED:
                    owner.travel.land(landing[1])
                    return None
        if span == 3 and not braking:
            has_feedback = ground is not None and ground[0] >= first_tick
            elapsed = owner.actor._tick - first_tick
            # Intermediate corrections must not extend the low-thrust phase.
            if limited_thrust or (not has_feedback and elapsed >= 12):
                if (
                    elapsed >= 12 + weak_frames
                    or not owner.world.graph.in_bounds(landing)
                    or not owner.world.blocks.terrain.cruise_stance(landing)
                ):
                    braking = True
                else:
                    limited_thrust = True
            if has_feedback and owner.actor._tick - ground[0] >= 7:
                braking = True
        braking |= along >= span - (0.30 if span == 3 else 0.20)
        if owner.budget.remaining <= 0:
            return owner.outcome("budget")
        if limited_thrust:
            await owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, 0.0 if braking else 0.35))), ground_release=CONTROL_RELEASE)
        else:
            await owner.send_input(FrameIntent(steering=Steering(forward=not braking)), ground_release=CONTROL_RELEASE)
        await asyncio.sleep(0.05)
    return owner.abandon("unknown", "edge_unavailable")


class SlabLane:
    """Attempt-local evidence. Only the route budget and input stream survive this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing, *, continuation=None):
        self.source = source
        self.landing = landing
        self.continuation = continuation
        self.sx, self.sy, self.sz = self.source
        self.lx, _, self.lz = self.landing
        self.span = abs(self.lx - self.sx) + abs(self.lz - self.sz)
        self.dx, self.dz = (self.lx - self.sx) // self.span, (self.lz - self.sz) // self.span
        self.min_ticks = _LOWER_SLAB_MIN_TICKS + 9 * max(0, self.span - 4)
        self.heading = math.degrees(math.atan2(-self.dx, self.dz))
        self.bank_eye = self.sy + 1.62
        self.slab_eye = self.bank_eye - 0.5
        self.wire_eye = float(self.owner.actor.packets.protocol.binding.Vec3(y=self.bank_eye).y)
        self.wire_step = math.ldexp(1.0, math.frexp(self.wire_eye)[1] - 24)
        self.strip_margin = 0.5 - _PLAYER_HALF_WIDTH
        self.first_slab_footing = 0.5 + _PLAYER_HALF_WIDTH
        self.exit_column = self.span - 0.5
        self.exit_overlap = self.exit_column - _PLAYER_HALF_WIDTH
        self.landing_target = (self.sy, frozenset({(self.lx, self.lz)}))
        self.proposals = {}
        self.low_tick = self.exit_tick = None
        self.short_bank_overlap = False
        self.departed = False
        self.neutral_frames = 0
        self.rest = LandingRest()

        return await self.drive()

    def progress(self, position):
        return (position[0] - self.sx - 0.5) * self.dx + (position[2] - self.sz - 0.5) * self.dz

    def in_travel(self, position):
        x, y, z = position
        lateral = x - self.sx - 0.5 if self.dz else z - self.sz - 0.5
        return (
            abs(lateral) <= self.strip_margin
            and -self.strip_margin <= self.progress(position) <= self.span + self.strip_margin
            and self.slab_eye - 0.05 <= y <= self.bank_eye + 0.05
        )

    def on_exit(self, position):
        return self.progress(position) >= self.exit_column and abs(position[1] - self.bank_eye) <= 0.05

    def on_short_bank_overlap(self, position):
        return (
            self.span == 3
            and self.progress(position) >= self.exit_column - _PLAYER_HALF_WIDTH / 2
            and abs(position[1] - self.bank_eye) <= 0.05
        )

    def confirmed_runout(self):
        first = (self.lx + self.dx, self.sy, self.lz + self.dz)
        ground = self.owner.reports.server_grounding
        return (
            self.continuation == first
            and self.owner.edges.walks(self.landing, first) is True
            and self.owner.surfaces.dry_surface_level(first) is not None
            and ground is not None
            and ground[1]
            and ground[0] >= self.exit_tick
            and self.owner.actor.position is ground[2]
            and self.owner.surfaces.at_center(self.landing, ground[2][0], ground[2][2])
        )

    def observe(self, tick, on_ground, position, _vertical_delta):
        if self.departed or not self.proposals:
            return
        proposal = self.owner.actor.input_position if tick is None else self.proposals.get(tick)
        if proposal is None:
            return
        if (
            not self.in_travel(position)
            or math.hypot(position[0] - proposal[0], position[2] - proposal[2]) > _PLAYER_HALF_WIDTH
        ):
            self.departed = True
            return
        along = self.progress(position)
        over_slabs = self.first_slab_footing <= along <= self.exit_overlap
        at_bank_height = abs(position[1] - self.bank_eye) <= 0.05
        if self.exit_tick is not None:
            self.departed = on_ground is False or not (
                self.on_exit(position) or (self.short_bank_overlap and self.on_short_bank_overlap(position))
            )
        elif self.low_tick is not None and on_ground and over_slabs and at_bank_height:
            # A grounded position report can contradict the low footing without a client tick.
            self.departed = True
        if tick is None or not on_ground or self.departed:
            return
        if abs(position[1] - self.slab_eye) <= 0.05:
            if over_slabs:
                self.low_tick = tick
            else:
                self.departed = True
        elif self.low_tick is None and self.on_short_bank_overlap(position):
            # A short crossing can reach the verified far bank before
            # stock BDS sends any low-slab correction. Its typed shore
            # report authorizes centering, not arrival by itself.
            self.short_bank_overlap = True
            self.exit_tick = tick
        elif at_bank_height and self.low_tick is not None and self.low_tick < tick and along > self.exit_overlap:
            # The footprint can step up before its center reaches the exit column.
            if along >= self.exit_column:
                self.exit_tick = tick
        elif self.low_tick is not None or not at_bank_height or along > self.first_slab_footing:
            self.departed = True

    def register_step(self, _origin, position):
        if not self.in_travel(position):
            raise _LowerSlabDeparture
        # send() can synchronously dispatch a correction for the tick it is submitting.
        self.proposals[self.owner.actor._tick] = position

    def can_brake(self):
        if (
            self.departed
            or self.owner.reports.teleport_pending is not None
            or self.owner.world.graph.edge(self.source, self.landing) is not True
            or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
        ):
            return False
        x, y, z = self.owner.actor.input_position
        vx, _, vz = self.owner.motion.velocity
        return self.in_travel((x, y, z)) and self.in_travel((x + vx, y, z + vz))

    async def drive(self):
        with self.owner.actor.route_signals.track_position(self.observe):
            try:
                async with self.owner.release_on_exit(budgeted=True, guard=self.can_brake):
                    while True:
                        result = self.owner.interrupted()
                        if result is not None:
                            return result
                        if self.departed or (self.proposals and self.owner.reports.teleport_pending is not None):
                            return self.owner.abandon("unreachable", "position_changed")
                        status = self.owner.surfaces.stance_failure(
                            self.owner.world.graph.edge(self.source, self.landing), self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                        )
                        if status is not None:
                            return self.owner.abandon(status, "edge_unavailable")

                        position = self.owner.actor.input_position
                        x, y, z = position
                        vx, _, vz = self.owner.motion.velocity
                        still = max(abs(vx), abs(vz)) < _REST_SPEED
                        if not self.proposals:
                            if not self.owner.budget.fits(self.min_ticks):
                                return self.owner.outcome("budget")
                            observed = self.owner.actor.position
                            walked_here = (
                                self.owner.motion.pending_landing is None
                                and self.owner.motion.fall_velocity is None
                                and self.owner.actor._at_standing_height(self.sy, tolerance=0.001)
                                and verified_prefix(self.owner,self.source, observed, mixed_surfaces=True)
                            )
                            observed_here = (
                                observed is not None
                                and self.owner.surfaces.at_center(self.source, observed[0], observed[2])
                                and y == observed[1]
                                and (self.owner.reports.ground_correction_tick is not None or abs(y - self.wire_eye) <= self.wire_step)
                            )
                            if (
                                not self.owner.actor._at_standing_height(self.sy)
                                or self.owner.reports.observed_ground is False
                                or not still
                                or not self.owner.surfaces.at_center(self.source, x, z)
                                or not (observed_here or walked_here)
                            ):
                                return self.owner.abandon("unknown", "edge_unavailable")
                            if self.owner.reports.teleport_pending is not None or self.owner.motion.jump_was_pressed:
                                await self.owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, 0.0))))
                                await asyncio.sleep(0.05)
                                continue
                            self.owner.travel.use_ground_velocity = True
                        elif not self.in_travel(position):
                            return self.owner.abandon("unreachable", "position_changed")

                        resting_on_exit = (
                            self.exit_tick is not None
                            and self.owner.reports.observed_ground is True
                            and still
                            and self.on_exit(position)
                            and self.owner.surfaces.at_center(self.landing, x, z)
                        )
                        if resting_on_exit:
                            self.rest.observe(position, .025)
                            if self.confirmed_runout() or self.rest.frames >= _LOWER_SLAB_SETTLE_FRAMES:
                                self.owner.actor.finish_landing()
                                return None
                        else:
                            self.rest.observe(None)
                        if self.owner.budget.remaining <= 0:
                            return self.owner.outcome("budget")
                        if self.neutral_frames >= _LOWER_SLAB_NEUTRAL_LIMIT:
                            return self.owner.abandon("unknown", "edge_unavailable")

                        # Aim for the first bank's center including the distance of an ordinary release.
                        coast = (vx * self.dx + vz * self.dz) * _GROUND_FRICTION / (1 - _GROUND_FRICTION)
                        distance = self.span - self.progress(position) - coast
                        forward = 0.0 if abs(distance) <= 0.025 else max(-0.22, min(0.55, distance * 1.8))
                        self.owner.actor._set_facing(0.0, self.heading)
                        await self.owner.send_input(FrameIntent(
                                  jump=JumpIntent(landing_target=self.landing_target if not self.proposals else None),
                                  steering=Steering(move_vector=(0.0, forward)),
                                  hooks=SubmissionChecks(validate_step=self.register_step),
                              ), ground_release=CONTROL_RELEASE if forward else None)
                        if not forward:
                            self.owner.settled_controls()
                        self.neutral_frames = 0 if forward else self.neutral_frames + 1
                        self.rest.neutral_sent(not forward)
                        await asyncio.sleep(0.05)
            except _LowerSlabDeparture:
                return self.owner.abandon("unreachable", "position_changed")


class UnsafeStep(Exception):
    pass


class StairAscent:
    """Attempt-local evidence. Only the route budget and input stream survive this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        self.tx, self.ty, self.tz = self.landing[0] + 0.5, self.landing[1] + 1.62, self.landing[2] + 0.5
        x, y, z = self.owner.actor.input_position
        self.door = self.owner.world.graph.is_door(self.landing)
        self.source_height = self.source[1] - (_GRASS_PATH_DROP if self.door else 0)
        if (
            not self.owner.surfaces.reached_cell(self.source, x, z)
            or not self.owner.actor._at_standing_height(self.source_height, tolerance=0.005)
            or self.owner.reports.observed_ground is not True
            or self.owner.reports.teleport_pending is not None
        ):
            return self.owner.abandon("unknown", "position_changed")
        self.axis = 0 if self.source[0] != self.landing[0] else 2
        self.along, self.lateral = (self.tx, self.tz) if self.axis == 0 else (self.tz, self.tx)
        self.doorway = None
        if self.door:
            panel = self.owner.world.blocks._open_door_panel(self.landing)
            if not isinstance(panel, tuple):
                return self.owner.abandon("unknown" if panel is None else "unreachable", "edge_unavailable")
            self.doorway = self.source, self.landing, panel
            end = (self.tx, z) if self.axis == 0 else (x, self.tz)
            level = stair_height(self.owner.world.blocks, (x, self.source_height, z), end, self.axis, doorway=self.doorway)
            if level is False or level != self.landing[1]:
                return self.owner.abandon("unknown" if level is None else "unreachable", "edge_unavailable")
        self.yaw = math.atan2(self.source[0] - self.landing[0], self.landing[2] - self.source[2])
        self.owner.actor._set_facing(0.0, math.degrees(self.yaw))
        self.bank_tick = None
        self.ascent_reports = self.owner.reports.travel_reports
        self.generation = self.owner.reports.pose_generation

        self.validate = self.check_coast if self.door else None
        return await self.drive()

    def edge_status(self):
        safe = self.owner.world.graph.edge(self.source, self.landing)
        if safe is True and self.doorway is not None:
            return self.owner.world.blocks._open_door_panel(self.landing) == self.doorway[2]
        return safe

    def walk_height(self, next_x, next_z):
        x, y, z = self.owner.actor.input_position
        units = 16 if self.door else 2
        feet = round((y - 1.62) * units) / units
        if abs(y - 1.62 - feet) > 0.005 or not self.source_height <= feet <= self.landing[1]:
            raise UnsafeStep("unknown")
        origin = (x, feet, z)
        if self.door:
            if (
                self.owner.reports.observed_ground is not True
                or self.owner.reports.teleport_pending is not None
                or self.owner.reports.pose_generation != self.generation
                or not self.owner.actor._at_standing_height(feet, tolerance=0.005)
            ):
                raise UnsafeStep("unknown")
            standing = stair_height(self.owner.world.blocks, origin, (x, z), self.axis, doorway=self.doorway)
            if standing is False or standing != feet:
                raise UnsafeStep("unreachable" if standing is False else "unknown")
        level = stair_height(self.owner.world.blocks, origin, (next_x, next_z), self.axis, doorway=self.doorway)
        if level is None or level is False or level > self.landing[1]:
            raise UnsafeStep("unknown" if level is None else "unreachable")
        return level + 1.62

    def check_coast(self, origin, proposal):
        x, z = (origin[i] + (proposal[i] - origin[i]) / (1 - _GROUND_FRICTION) for i in (0, 2))
        self.walk_height(x, z)

    async def release_stair_input(self):
        # Terminal neutral input is allowed after the frame budget.
        for _ in range(2):
            if not can_release_input(self.owner) or (not self.door and self.owner.expired()):
                break
            try:
                if self.door and (
                    self.edge_status() is not True or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                ):
                    raise UnsafeStep
                await self.owner.release_frame(FrameIntent(
                          steering=Steering(move_vector=(0.0, 0.0)),
                          ground=GroundConstraints(walk_height=self.walk_height),
                          hooks=SubmissionChecks(validate_step=self.validate),
                      ))
            except UnsafeStep:
                # Release keys without projecting travel into unverified geometry.
                await self.owner.release_frame(FrameIntent())
            self.owner.settled_controls()

    async def drive(self):
        failure = None
        try:
            while True:
                stop = self.owner.interrupted()
                if stop is not None:
                    return stop
                safe = self.edge_status()
                if safe is not True or not self.owner.actor._standard_ground_motion(self.owner.world.blocks):
                    return self.owner.abandon("unknown" if safe is None else "unreachable", "edge_unavailable")
                x, y, z = self.owner.actor.input_position
                grounded = self.owner.reports.server_grounding
                if self.bank_tick is not None:
                    if self.door:
                        try:
                            self.walk_height(x, z)
                        except UnsafeStep as error:
                            return self.owner.abandon(str(error), "position_changed")
                    report = self.owner.reports.ground_move
                    observed_landing = (
                        report is not None and report.sequence > self.ascent_reports
                        and report.sequence == self.owner.reports.travel_reports
                        and report.after(self.bank_tick - 1, require_tick=True)
                        and report.observation is self.owner.actor.position_observation
                        and math.dist(report.observation.position, (self.tx, self.ty, self.tz)) < 0.1
                        or grounded is not None
                        and grounded[0] >= self.bank_tick
                        and grounded[1]
                        and (not self.door or self.owner.actor.position is grounded[2])
                        and math.dist(grounded[2], (self.tx, self.ty, self.tz)) < 0.1
                    )
                    # A full-width bank can support a settled, uninterrupted ascent
                    # even when the server sends no new pose acknowledgement.
                    stopped_on_bank = (
                        self.owner.reports.travel_reports == self.ascent_reports
                        and self.owner.actor._tick - self.bank_tick == 7
                        and (not self.door or self.owner.reports.pose_generation == self.generation)
                        and self.owner.reports.teleport_pending is None
                        and self.owner.actor._at_standing_height(self.landing[1], tolerance=0.005)
                        and math.hypot(x - self.tx, z - self.tz) < 0.05
                        and stair_height(self.owner.world.blocks, (x, self.landing[1], z), (x, z), self.axis, doorway=self.doorway)
                        == self.landing[1]
                    )
                    if (
                        (observed_landing or stopped_on_bank)
                        and self.owner.reports.observed_ground is True
                        and math.dist((x, y, z), (self.tx, self.ty, self.tz)) < 0.1
                        and self.owner.surfaces.horizontal_speed() < _REST_SPEED
                    ):
                        self.owner.travel.accepted_level = self.landing[1]
                        self.owner.settled_controls()
                        return None
                    if self.owner.actor._tick - self.bank_tick > 6:
                        return self.owner.abandon("unknown", "edge_unavailable")
                if self.owner.budget.remaining <= 0:
                    return self.owner.outcome("budget")
                across = z if self.axis == 0 else x
                if self.bank_tick is None and abs(across - self.lateral) >= 0.1:
                    return self.owner.abandon("unreachable", "position_changed")
                # Revalidate the actual corrected stripe; do not steer sideways over a tread.
                directions = (
                    (0.0, 0.0)
                    if self.bank_tick is not None
                    else self.owner.actor._ground_target_directions(
                        self.tx - x if self.axis == 0 else 0.0, self.tz - z if self.axis == 2 else 0.0, self.yaw
                    )
                )
                if directions is None:
                    return self.owner.abandon("unknown", "edge_unavailable")
                try:
                    tick = await self.owner.send_input(FrameIntent(
                                     steering=Steering(move_vector=directions),
                                     ground=GroundConstraints(walk_height=self.walk_height),
                                     hooks=SubmissionChecks(validate_step=self.validate),
                                 ), count_motion=directions != (0., 0.),
                                  ground_release=CONTROL_RELEASE if directions != (0., 0.) else None)
                except UnsafeStep as error:
                    return self.owner.abandon(str(error), "edge_unavailable")
                if directions == (0., 0.):
                    self.owner.settled_controls()
                if (
                    self.bank_tick is None
                    and abs(self.owner.actor.input_position[self.axis] - self.along) < 0.05
                    and abs(self.owner.actor.input_position[1] - self.ty) < 0.005
                ):
                    self.bank_tick = tick
                await asyncio.sleep(0.05)
        except (Exception, asyncio.CancelledError) as error:
            failure = error
            raise
        finally:
            if self.owner.controls.release_input:
                # Keep the shared obligation until a neutral actually returns.
                # At a door only a ready writer may run during exception cleanup.
                timeout = (asyncio.timeout(0) if failure is not None else
                           asyncio.timeout_at(self.owner.budget.deadline))
                try:
                    if self.door:
                        async with timeout:
                            await self.release_stair_input()
                    else:
                        await self.release_stair_input()
                except (Exception, asyncio.CancelledError) as error:
                    if failure is not None:
                        failure.add_note(f"navigation stair input release failed: {error!r}")
                    elif not (isinstance(error, TimeoutError) and timeout.expired()):
                        raise
                finally:
                    if self.owner.controls.release_input:
                        # A level-ground coast cannot safely substitute for stair geometry.
                        if self.owner.dimension_is_current() and self.owner.actor._can_send_input:
                            self.owner.actor.defer_ground_release()
                        self.owner.transfer_release()
