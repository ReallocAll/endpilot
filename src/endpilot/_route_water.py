"""Execute swimming and wading legs and preserve shore evidence."""

from __future__ import annotations
from .navigation_terrain_facts import footprint_cells
from ._route_approach import verified_prefix

import asyncio
import math

from ._route_state import CONTROL_RELEASE
from ._route_direct import preview_window

from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks

from ._route_motion import _WADING_FACE_INSET, _WATER_PHASE_TICKS, _StraightWalkUnsafe, _WalkInterrupted, _walking_footprint
from ._water_terrain import _TURN_RADIUS, _OpenWaterShore, _RoofedWaterShore, _WadingShore
from .navigation import _WATER_SHORT_SPAN
from .simulation import _AIR_FRICTION, _GROUND_FRICTION, _PLAYER_HALF_WIDTH, _PLAYER_HEIGHT, _POSE_TOLERANCE, _REST_SPEED, _manual_acceleration


def check_footing(owner, current_y):
    """Validate carried shore support until a grounded correction or a proved dry rise."""
    if owner.travel.water_footing is not None:
        generation, sequence, _ = owner.travel.water_footing
        correction = owner.reports.server_grounding
        if (
            owner.reports.pose_generation != generation
            or owner.reports.teleport_pending is not None
            or sequence == owner.reports.external_motion_position_sequence
        ):
            return owner.abandon("unknown", "position_changed")
        if owner.actor._positions.sequence != sequence:
            if (
                correction is None
                or not correction[1]
                or correction[2] is not owner.actor.position
                or not owner.actor._at_standing_height(current_y)
            ):
                return owner.abandon("unknown", "position_changed")
            owner.travel.water_footing = None
        elif not owner.surfaces.water_has_footing(current_y, ground_walk=owner.reports.observed_ground is True):
            return owner.abandon("unknown", "edge_unavailable")
    return None


class SwimCrossing:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        self.sx, self.sy, self.sz = self.source
        lx, _, lz = self.landing
        self.span = abs(lx - self.sx) + abs(lz - self.sz)
        self.dx, self.dz = (lx - self.sx) // self.span, (lz - self.sz) // self.span
        self.heading = math.degrees(math.atan2(-self.dx, self.dz))
        self.eye_y = self.sy + 1.62
        self.wire_eye = float(self.owner.actor.packets.protocol.binding.Vec3(y=self.eye_y).y)
        self.height_step = math.ldexp(1.0, math.frexp(self.wire_eye)[1] - 24)
        self.lip_distance = self.span - 0.5
        self.shore = self.owner.world.graph._water_shore(self.source, self.landing, self.span)
        if isinstance(self.shore, _WadingShore):
            if self.shore.bend is not None:
                plan = self.owner.cursor.plan
                if plan is None or (source, self.shore.bend.corner, landing) not in plan.water_turns:
                    return self.owner.abandon("unknown", "edge_unavailable")
            return await WadingCrossing(self.owner).run(self.source, self.landing, self.shore)
        self.roofed = isinstance(self.shore, _RoofedWaterShore)
        if self.roofed:
            self.length, self.backstop, shallow_entry = 1, True, False
        elif isinstance(self.shore, _OpenWaterShore):
            self.length, self.backstop = self.shore.length, self.shore.backstop
            shallow_entry = self.shore.shallow_entry
        else:
            return self.owner.abandon(self.owner.surfaces.stance_failure(self.shore), "edge_unavailable")
        self.active_entry = shallow_entry or self.backstop
        self.early_ascent = not self.backstop and self.span > _WATER_SHORT_SPAN
        self.needs_level_input = self.early_ascent and self.span == 8
        self.aim_distance = 3.25 if self.needs_level_input else 3.0 if self.early_ascent else 0.35
        self.entry_face = (0.5 if self.roofed else 1.5) + _PLAYER_HALF_WIDTH
        self.minimum_eye = self.eye_y - (self.shore.depth if self.roofed else 3) - 0.001
        self.maximum_eye = self.eye_y + (self.shore.headroom - 1.8 if self.roofed else 0.70)
        self.runout_end = self.lip_distance + self.length - _PLAYER_HALF_WIDTH
        self.deck = frozenset((lx + self.dx * n, lz + self.dz * n) for n in range(self.length))
        self.entry_tick = self.owner.actor._tick
        self.entry_generation = self.owner.reports.pose_generation
        self.first_tick = self.last_sent = self.swim_tick = self.wall_contact_tick = self.tilt_tick = self.rise_tick = self.rim_tick = None
        self.confirmed_swim_tick = None
        self.settle_ground_tick = None
        self.air_at_entry = 0
        self.roofed_rise_speed = 0.0
        self.roofed_cutover = None
        self.cleared_submerged_step = False
        self.observation = self.grounded = None
        self.departed = False
        self.owns_sprint = self.owns_sneak = False
        self.phase, self.frames = "enter", 0

        return await self.drive()

    def stage(self, name):
        self.phase, self.frames = name, 0

    def progress(self, position):
        return (position[0] - self.sx - 0.5) * self.dx + (position[2] - self.sz - 0.5) * self.dz

    def in_lane(self, position):
        return abs((position[0] - self.sx - 0.5) * self.dz - (position[2] - self.sz - 0.5) * self.dx) <= 0.20

    def submerged_step_face(self, position):
        # A small dip can expose a one-block rise under the last wet
        # column. At this depth only the preceding source column is clear.
        if self.roofed or not self.backstop or not self.eye_y - 4.001 <= position[1] < self.minimum_eye:
            return None
        column = self.span - 2
        face = column + 0.5 - _PLAYER_HALF_WIDTH
        if not column - 0.5 + _PLAYER_HALF_WIDTH <= self.progress(position) <= face + 0.001:
            return None
        water = (self.sx + column * self.dx, self.sy - 4, self.sz + column * self.dz)
        step = (water[0] + self.dx, water[1], water[2] + self.dz)
        if self.owner.world.blocks.terrain.still_water(water) is True and self.owner.world.blocks._dry_full_support(step) is True:
            return face
        return None

    def constrain_step(self, origin, proposal):
        if not self.in_lane(origin) or not self.in_lane(proposal):
            raise _StraightWalkUnsafe
        start, end = self.progress(origin), self.progress(proposal)
        low = -0.20
        high = self.runout_end
        face = self.backstop
        if self.roofed and not self.minimum_eye <= proposal[1] <= self.maximum_eye:
            raise _StraightWalkUnsafe
        if proposal[1] < self.eye_y - 0.001:
            low = self.entry_face
            high = self.lip_distance - _PLAYER_HALF_WIDTH
            face = True
            if proposal[1] < self.minimum_eye:
                face_at_depth = self.submerged_step_face(origin)
                if face_at_depth is None:
                    raise _StraightWalkUnsafe
                high = face_at_depth
        if start < low - 0.001 or start > high + 0.001 or end < low - 0.001:
            raise _StraightWalkUnsafe
        if end > high:
            if not face:
                raise _StraightWalkUnsafe
            # Keep thrust at the known solid face while reporting the
            # contact pose and removing velocity into the wall.
            adjustment = high - 0.0001 - end
            return proposal[0] + self.dx * adjustment, proposal[2] + self.dz * adjustment
        return proposal[0], proposal[2]

    def on_deck(self, position):
        return (
            position is not None
            and self.in_lane(position)
            and abs(position[1] - self.eye_y) <= 0.05
            and self.lip_distance + _PLAYER_HALF_WIDTH <= self.progress(position) <= self.runout_end + 0.001
        )

    def observed_water(self, position):
        x, y, z = position
        minimum_progress = self.entry_face if self.roofed else 2.50 if self.active_entry else 1.60
        return (
            minimum_progress <= self.progress(position) <= self.lip_distance - 0.29
            and self.owner.world.blocks.terrain.still_water((math.floor(x), math.floor(y - 1.62), math.floor(z))) is True
        )

    def exited_swimming(self):
        return (
            self.confirmed_swim_tick is not None
            and self.owner.actor._swimming is False
            and self.owner.actor._swim_metadata_tick > self.confirmed_swim_tick
        )

    def observe(self, tick, on_ground, position, dy):
        if self.first_tick is None or (tick is not None and tick < self.first_tick):
            return
        along, y = self.progress(position), position[1]
        if (
            not self.in_lane(position)
            or not -0.20 <= along <= self.runout_end + 0.001
            or y > self.maximum_eye
            or (y < self.minimum_eye and self.submerged_step_face(position) is None)
            or (along > self.lip_distance - _PLAYER_HALF_WIDTH + 0.03 and y < self.eye_y - 0.05)
        ):
            self.departed = True
            return
        if self.rim_tick is not None and y < self.eye_y - 0.05:
            self.departed = True
            return
        if self.grounded is not None and (
            on_ground is False or not self.on_deck(position) or math.dist(self.grounded[1], position) > 0.035
        ):
            self.grounded = None
        if tick is None:
            return
        self.observation = (tick, on_ground, position)
        if self.tilt_tick is not None and tick >= self.tilt_tick and not on_ground:
            if self.roofed:
                self.roofed_rise_speed = dy if 0.0 < dy <= 0.300001 else 0.0
            if (
                dy > 0.05
                and y < self.eye_y - 0.05
                and (self.observed_water(position) if self.early_ascent else self.lip_distance - 0.36 <= along < self.lip_distance)
            ):
                self.rise_tick = tick
            if (
                self.rise_tick is not None
                and tick > self.rise_tick
                and y >= self.eye_y - 0.05
                and self.lip_distance - 0.32 <= along <= self.lip_distance + 1.5
            ):
                self.rim_tick = tick if self.rim_tick is None else self.rim_tick
        if (
            (self.roofed or self.cleared_submerged_step)
            and self.rise_tick is not None
            and tick > self.rise_tick
            and on_ground
            and self.on_deck(position)
        ):
            self.rim_tick = tick if self.rim_tick is None else self.rim_tick
        if self.rim_tick is not None and tick >= self.rim_tick and on_ground and self.on_deck(position) and self.grounded is None:
            self.grounded = (tick, position)

    def roofed_rise_height(self, x, z):
        y = self.owner.actor.input_position[1]
        if self.phase == "rise" and self.rise_tick is not None and self.owner.actor._tick <= self.rise_tick + 6 and y < self.eye_y:
            # Carry the measured climb towards the lip between sparse
            # corrections. The roof leaves room for the standing pose.
            return min(self.eye_y, y + self.roofed_rise_speed)
        return y

    def advance_swim(self, air):
        """Advance through entry, submersion and lift only on current swim evidence."""
        current = self.observation
        if current is not None and (
            self.last_sent is None or current[0] > self.last_sent or current[2] != self.owner.actor.position
        ):
            current = None
        if self.phase == "enter" and current is not None and not current[1] and self.observed_water(current[2]):
            self.air_at_entry = air
            self.stage("submerge")
        if self.phase == "submerge" and self.active_entry and self.owns_sneak and air < self.air_at_entry:
            self.stage("stand")
        if (
            self.phase == "submerge"
            and not self.active_entry
            and current is not None
            and not current[1]
            and air < self.air_at_entry
            and current[2][1] < self.sy - 0.03
            and self.observed_water(current[2])
            and max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) <= 0.035
        ):
            self.stage("prime")
        if (
            self.phase == "start"
            and self.swim_tick is not None
            and self.owner.actor._swimming is True
            and self.owner.actor._swim_metadata_tick >= self.swim_tick
        ):
            self.confirmed_swim_tick = self.owner.actor._swim_metadata_tick
            self.stage("wall")
        # Longer crossings start rising from a correction after swim input
        # and confirmed by the current pose. A six-column crossing first
        # commits a level input from that correction.
        if (
            self.phase == "step_lift"
            and current is not None
            and not current[1]
            and current[2] is self.owner.actor.position
            and current[2][1] >= self.minimum_eye
        ):
            # Clear the submerged step before entering the ordinary
            # wall approach. Holding the same rise through both
            # contacts otherwise changes the dry bank takeoff.
            self.cleared_submerged_step = True
            self.stage("wall")
            self.wall_contact_tick = None
        if self.phase == "wall" and self.owner.actor._swimming is True and current is not None and not current[1]:
            step_face = self.submerged_step_face(current[2])
            touching_step = (
                step_face is not None
                and abs(self.progress(current[2]) - step_face) <= 0.001
                and current[2] is self.owner.actor.position
            )
            close = (
                self.progress(self.owner.actor.input_position) >= self.lip_distance - 0.80
                if self.roofed
                else self.progress(current[2]) >= self.lip_distance - self.aim_distance
                or (self.wall_contact_tick is not None and self.owner.actor._swim_metadata_tick >= self.wall_contact_tick)
            )
            if touching_step:
                self.stage("step_lift")
            elif (
                self.observed_water(current[2])
                and close
                and (
                    not self.early_ascent
                    or (
                        current[0] > self.swim_tick
                        and current[0] >= self.confirmed_swim_tick
                        and current[2] is self.owner.actor.position
                        and self.owner.reports.observed_ground is False
                    )
                )
                and (
                    not self.needs_level_input
                    or (self.owner.actor._tick >= current[0] + 2 and self.owner.actor.input_position is not current[2])
                )
            ):
                self.stage("rise")
                self.tilt_tick = self.owner.actor._tick

    def settle_deck(self):
        """Keep reported footing distinct from a carried, roof-constrained rise."""
        # Once clear of the lip, an open bank allows a coast.
        # A short bank holds forward against the step until ground is observed.
        coast_start = self.lip_distance + (0.30 if self.length <= 3 else 0.55)
        along = self.progress(self.owner.actor.input_position)
        vx, _, vz = self.owner.motion.velocity
        air_thrust = _manual_acceleration(self.owner.actor._movement_speed, grounded=False, sprinting=True)
        one_more_coast = along + (vx * self.dx + vz * self.dz + air_thrust) / (1 - _AIR_FRICTION)
        if (
            self.roofed
            and self.phase == "rise"
            and self.roofed_cutover is None
            and self.rise_tick is not None
            and self.roofed_rise_speed > 0.0
            and self.owner.actor._tick <= self.rise_tick + 7
            and self.observation is not None
            and self.observation[2] is self.owner.actor.position
            and along > self.lip_distance - _PLAYER_HALF_WIDTH
            and abs(self.owner.actor.input_position[1] - self.eye_y) <= 0.001
        ):
            # A submitted frame carried the measured rise over the
            # support. The single backed bank contains the rest of the sweep.
            self.roofed_cutover = self.owner.actor._positions.sequence
        modeled_deck = (
            self.roofed_cutover is not None
            and self.owner.actor._positions.sequence == self.roofed_cutover
            and self.owner.reports.pose_generation == self.entry_generation
            and self.exited_swimming()
            and self.on_deck(self.owner.actor.input_position)
        )
        if self.phase == "rise" and modeled_deck:
            self.stage("brake")
            self.owner.actor.steer_sprint(False)
        if (
            self.phase == "rise"
            and self.rim_tick is not None
            and self.rim_tick <= self.last_sent
            and (
                self.grounded is not None or (not self.backstop and (along >= coast_start or one_more_coast > self.runout_end))
            )
        ):
            self.stage("brake")
            self.owner.actor.steer_sprint(False)
        actual_deck = (
            self.grounded is not None
            and self.grounded[0] <= self.last_sent
            and self.owner.reports.observed_ground is True
            and self.exited_swimming()
            and self.on_deck(self.owner.actor.position)
        )
        if self.phase == "brake" and (actual_deck or modeled_deck):
            self.settle_ground_tick = self.grounded[0] if actual_deck else None
            self.stage("settle")
        if self.phase == "settle":
            if not (actual_deck or modeled_deck):
                return self.owner.abandon("unknown", "edge_unavailable")
            if actual_deck and self.grounded[0] != self.settle_ground_tick:
                self.settle_ground_tick = self.grounded[0]
                self.frames = 0
            if (
                self.frames >= 6
                and math.isclose(self.owner.actor._movement_speed, 0.1, rel_tol=0, abs_tol=1e-6)
                and max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) < _REST_SPEED
            ):
                correction = self.owner.reports.server_grounding
                cells = frozenset((x, self.sy, z) for x, z in self.deck)
                if (
                    actual_deck
                    and correction is not None
                    and correction[1]
                    and correction[2] is self.owner.actor.position
                ):
                    self.owner.travel.water_runout = (self.owner.reports.pose_generation, self.owner.actor.position, cells)
                elif modeled_deck:
                    self.owner.travel.water_footing = self.entry_generation, self.roofed_cutover, cells
                self.owner.actor.finish_landing()
                self.owner.actor._set_facing(0.0, self.heading)
                self.owner.settled_controls()
                return True
        return False

    async def drive(self):
        try:
            with self.owner.actor.route_signals.track_position(self.observe):
                return await self._drive_observed()
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "position_changed")
        finally:
            self.owner.actor.route_signals.water_swim_tick = None
            if self.owner.controls.release_input:
                # A neutral abort is safe at the current pose. Its
                # remaining drift has not necessarily passed the sweep.
                self.owner.travel.use_ground_velocity = False
            if self.owns_sneak:
                self.owner.actor.steer_sneak(False, release_generation=self.entry_generation)
            if self.owns_sprint:
                self.owner.actor.release_sprint_key()

    async def _drive_observed(self):
        while True:
            result = self.owner.interrupted()
            if result is not None:
                return result
            if (
                self.owner.reports.pose_generation != self.entry_generation
                or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
                or self.owner.reports.teleport_pending is not None
                and self.owner.actor._tick > self.entry_tick
            ):
                return self.owner.abandon("unknown", "position_changed")
            if self.departed:
                return self.owner.abandon("unknown", "position_changed")
            air = self.owner.actor._navigation_air_supply()
            current_shore = self.owner.world.graph._water_shore(self.source, self.landing, self.span)
            clear = None if current_shore is None else current_shore == self.shore
            status = self.owner.surfaces.stance_failure(
                clear,
                self.owner.actor._standard_motion(self.owner.world.blocks, owns_sprint=self.owns_sprint, owns_sneak=self.owns_sneak),
            )
            if status is not None:
                return self.owner.abandon(status, "edge_unavailable")
            if air is None or air < 80:
                return self.owner.abandon("unknown", "edge_unavailable")
            if self.first_tick is None:
                if not self.owner.planner.water_entry_fits(self.shore):
                    return self.owner.outcome("budget")
                observed = self.owner.actor.position
                x, y, z = self.owner.actor.input_position
                at_source = observed is not None and (
                    self.owner.surfaces.at_center(self.source, observed[0], observed[2])
                    or verified_prefix(self.owner,self.source, observed, carried=self.owner.travel.water_window_approach)
                )
                if (
                    not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
                    or not self.owner.actor._water_ready()
                    or not self.owner.actor._at_standing_height(self.sy)
                    or self.owner.reports.observed_ground is False
                    or not at_source
                    or not self.owner.surfaces.at_center(self.source, x, z)
                    or max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) >= _REST_SPEED
                    or y != observed[1]
                    or (self.owner.reports.ground_correction_tick is None and abs(y - self.wire_eye) > self.height_step)
                ):
                    return self.owner.abandon("unknown", "edge_unavailable")
                if self.owner.reports.teleport_pending is not None or self.owner.motion.jump_was_pressed:
                    await self.owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, 0.0))))
                    await asyncio.sleep(0.05)
                    continue
                self.first_tick = self.owner.actor._tick
                self.owner.travel.use_ground_velocity = True

            self.advance_swim(air)
            deck = self.settle_deck()
            if deck is not False:
                return None if deck is True else deck

            if self.owner.budget.remaining <= 2:
                return self.owner.outcome("budget")
            if self.frames >= _WATER_PHASE_TICKS[self.phase]:
                return self.owner.abandon("unknown", "edge_unavailable")
            if self.roofed and self.phase in ("enter", "submerge", "stand"):
                forward = 0.70 if self.phase == "enter" else 0.38
            elif self.phase == "enter":
                forward = 1.0 if self.active_entry else 0.45
            else:
                forward = float(
                    self.phase in ("start", "wall", "step_lift", "rise")
                    or (self.active_entry and self.phase in ("submerge", "stand", "prime"))
                )
            self.owner.actor._set_facing(-60.0 if self.phase in ("step_lift", "rise", "brake", "settle") else 0.0, self.heading)
            sneak_changed = self.active_entry and self.frames == 0 and self.phase in ("submerge", "stand")
            if sneak_changed:
                self.owner.actor.steer_sneak(self.phase == "submerge")
                self.owns_sneak = True
            if self.phase == "prime":
                self.owns_sprint = True
                self.owner.actor.steer_sprint(True)
            if self.phase == "start" and self.swim_tick is None:
                self.owner.actor.route_signals.water_swim_tick = self.owner.actor._tick
                self.swim_tick = self.last_sent = await self.owner.start_swimming((0.0, forward), constrain_horizontal=self.constrain_step)
            else:
                self.last_sent = await self.owner.send_input(FrameIntent(
                                           jump=JumpIntent(landing_target=(self.sy, self.deck) if self.last_sent is None else None),
                                           steering=Steering(move_vector=(0.0, forward), sneak_changed=sneak_changed),
                                           ground=GroundConstraints(constrain_horizontal=self.constrain_step, walk_height=self.roofed_rise_height if self.roofed else None),
                                       ), count_motion=forward > 0, ground_release=CONTROL_RELEASE)
            self.frames += 1
            if (
                self.backstop
                and self.phase == "wall"
                and self.wall_contact_tick is None
                and self.owner.actor.input_position[1] < self.eye_y - 0.001
                and self.progress(self.owner.actor.input_position) >= self.lip_distance - _PLAYER_HALF_WIDTH - 0.001
            ):
                # A correct contact prediction can suppress redundant position
                # corrections. Wait for swim metadata covering this frame.
                self.wall_contact_tick = self.last_sent
            if self.phase == "stand":
                self.owns_sneak = False
                self.stage("prime")
            elif self.phase == "prime":
                self.stage("start")
                if not self.active_entry:
                    continue
            await asyncio.sleep(0.05)


class WadingCrossing:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self, owner, *, bank=None):
        self.owner, self.bank = owner, bank

    async def run(self, source, landing, shore, *, lift=False, graph=None):
        self.graph = self.owner.world.graph if graph is None else graph
        self.source, self.landing, self.shore = source, landing, shore
        self.sx, start_y, self.sz = self.source
        lx, self.sy, lz = landing
        self.span = len(shore.depths)
        self.bend, self.offset = shore.bend, 0
        if self.bend is None:
            self.dx, self.dz = (lx - self.sx) // self.span, (lz - self.sz) // self.span
            exit_dx, exit_dz = self.dx, self.dz
        else:
            self.dx, self.dz = self.bend.incoming
            exit_dx, exit_dz = self.bend.outgoing
        lip = self.span - 0.5
        self.eye_y = self.sy + 1.62
        self.shelf_start = self.shore.depths.index(1, self.shore.shoal)
        self.deck = frozenset((lx + exit_dx * n, self.sy, lz + exit_dz * n) for n in range(self.shore.length))
        self.finish = lip + self.shore.length - _PLAYER_HALF_WIDTH
        air = self.owner.actor._navigation_air_supply()
        if not self.owner.planner.water_entry_fits(self.shore):
            return self.owner.outcome("budget")
        actor = self.owner.actor
        x, _, z = actor.input_position
        if (not actor._standard_ground_motion(self.owner.world.blocks)
            or (self.shore.depths[0] != 1 and not self.owner.surfaces.at_center(self.source, x, z))
            or (not lift and (not actor._at_standing_height(start_y) or self.owner.reports.observed_ground is False and self.bank is None))
            or self.owner.reports.teleport_pending is not None
            or self.owner.motion.jump_was_pressed
            or self.owner.surfaces.horizontal_speed() >= _REST_SPEED
            or not self.shore.entry_air_fits(air)
        ):
            return self.owner.abandon("unknown", "edge_unavailable")
        self.first_tick, self.generation = actor._tick, self.owner.reports.pose_generation
        self.source_air = self.swim_tick = self.swim_confirmed = None
        self.jump_tick = self.jump_sequence = self.wet_origin = None
        self.phase, self.held_sneak, self.held_sprint = "wade", False, False
        self.wet_ticks = self.settled = self.waiting_for_shelf = 0
        self.shelf_after = self.first_tick
        self.approach_jump = False
        if shore.depths[0] == 1:
            if not lift and not actor._wading_origin(self.graph, source):
                return self.owner.abandon("unknown", "edge_unavailable")
            self.wet_origin = self.jump_sequence = self.owner.actor._positions.sequence
            self.phase = "jump" if lift else "shelf_approach"
        return await self.drive()

    def in_turn(self, x, z):
        cx, _, cz = self.bend.corner
        return max(abs(x - cx - .5), abs(z - cz - .5)) <= _TURN_RADIUS + .5 - _PLAYER_HALF_WIDTH

    def heading(self):
        """Change the active axis only inside the verified deep turn volume."""
        if self.bend is None or self.phase != "swim":
            return math.degrees(math.atan2(-self.dx, self.dz))
        x, _, z = self.owner.actor.input_position
        vx, _, vz = self.owner.motion.velocity
        cx, _, cz = self.bend.corner
        ax, az = self.bend.incoming
        remaining = (cx + .5 - x) * ax + (cz + .5 - z) * az
        speed = vx * ax + vz * az
        if not self.offset:
            if not self.in_turn(x, z) or remaining > speed / (1 - _AIR_FRICTION):
                return math.degrees(math.atan2(-ax, az))
            self.offset = self.bend.offset
            self.sx, _, self.sz = self.bend.corner
            self.dx, self.dz = self.bend.outgoing
        # Aim at the outgoing centerline and damp lateral speed. Limit
        # the lateral input so the player continues advancing in the turn.
        acceleration = _manual_acceleration(self.owner.actor._movement_speed, False, True)
        side = max(-.85, min(.85, (.075 * remaining - .45 * speed) / acceleration))
        forward = math.sqrt(1 - side * side)
        return math.degrees(math.atan2(-(self.dx * forward + ax * side), self.dz * forward + az * side))

    def along(self, pos):
        distance = self.offset + (pos[0] - self.sx - .5) * self.dx + (pos[2] - self.sz - .5) * self.dz
        if (-.2 - _POSE_TOLERANCE <= distance < -.2 and self.shore.depths[0] == 1
                and self.owner.actor._tick == self.first_tick and pos == self.owner.actor.position
                and self.owner.actor._wading_origin(self.graph, self.source)):
            return -.2
        return distance

    def clear_lane(self, pos):
        x, y, z = pos
        clearance = 3 - _PLAYER_HEIGHT if self.shore.depths[0] == 1 and self.span == 1 else .70
        if not self.eye_y - 3.001 <= y <= self.eye_y + clearance:
            return False
        if self.bend is not None and self.in_turn(x, z):
            return True
        end = self.bend.offset if self.bend is not None and not self.offset else self.finish
        return (abs((x - self.sx - .5) * self.dz - (z - self.sz - .5) * self.dx) <= .20
                and self.offset - .20 <= self.along(pos) <= end + .001)

    def below_bed(self, column, y):
        depth = self.shore.depths[column] if column < self.span else 0
        return depth < 3 and y < self.eye_y - depth - 0.001

    def bed_face(self, column):
        return column - 0.5 - _PLAYER_HALF_WIDTH

    def against_submerged_step(self):
        position = self.owner.actor.input_position
        return any(self.below_bed(column, position[1])
                   and abs(self.along(position) - self.bed_face(column)) <= .001
                   for column in range(self.shore.shoal, self.span))

    def constrain(self, origin, proposal):
        # The exit arc stays below the top of a full step behind a
        # one-cell bank. Clip thrust at its face, never on an open shore.
        if self.shore.length == 1 and (over := self.along(proposal) - self.finish) > 0:
            proposal = (proposal[0] - self.dx * (over + .0001), proposal[1],
                        proposal[2] - self.dz * (over + .0001))
        if not self.clear_lane(origin) or not self.clear_lane(proposal):
            raise _StraightWalkUnsafe
        start, end = self.along(origin), self.along(proposal)
        # The first neutral frame can shed residual motion away from the bank.
        if end < start - 0.001 and not (
            self.phase == "shelf" and self.owner.actor._tick == self.first_tick
            and self.owner.reports.observed_ground is True and self.wet_origin == self.jump_sequence
            and start - end < _REST_SPEED and self.on_wet_shelf(proposal)):
            raise _StraightWalkUnsafe
        # The known bed tops can clip motion into either a submerged
        # ledge or the last dry rise. Vertical proposal comes first.
        first = max(1, math.floor(start + 0.5 - _PLAYER_HALF_WIDTH))
        last = min(self.span, math.floor(end + 0.5 + _PLAYER_HALF_WIDTH))
        for column in range(first, last + 1):
            if not self.below_bed(column, proposal[1]):
                continue
            wall = self.bed_face(column)
            if start > wall + 0.001:
                raise _StraightWalkUnsafe
            offset = min(0.0, wall - _WADING_FACE_INSET - end)
            return proposal[0] + self.dx * offset, proposal[2] + self.dz * offset
        return proposal[0], proposal[2]

    def dry_surface(self, x, z):
        cells = _walking_footprint(self.sy, x, z)
        return self.eye_y if cells & self.deck else None

    def on_wet_shelf(self, position):
        return (
            abs(position[1] - (self.eye_y - 1)) <= 0.001
            and self.shelf_start - 0.5 + _PLAYER_HALF_WIDTH <= self.along(position) <= self.bed_face(self.span) + 0.001
        )

    def at_lip(self):
        return self.along(self.owner.actor.input_position) >= self.bed_face(self.span) - 0.10

    def reaches_wall(self, position):
        return (abs(self.along(position) - self.bed_face(self.span)) <= .001
                and self.eye_y - 1 < position[1] < self.eye_y)

    def reaches_bed(self, ground):
        # A descending report can end just above the shallow floor. Only
        # project the next vertical step if it actually meets that floor
        # and the player is already stopped against the observed bank.
        _, _, position, velocity = ground
        gap = position[1] - (self.eye_y - 1)
        return (velocity[1] <= 0 and -.001 <= gap <= -velocity[1] + .001
                and abs(self.along(position) - self.bed_face(self.span)) <= .001
                and self.owner.surfaces.horizontal_speed() < _REST_SPEED)

    def supported_at_lip(self, ground):
        position = self.owner.actor.input_position
        return (self.reaches_bed(ground) and self.on_wet_shelf(position)
                and abs(self.along(position) - self.bed_face(self.span)) <= .001)

    def shelf_height(self, x, z):
        return self.eye_y - 1

    def entering_shelf(self, ground):
        # The center can already be over the last shallow block while the
        # trailing edge still overhangs deeper water. Jump only from a fresh
        # server contact, never from a projected coast to the wall.
        tick, _, position, velocity = ground
        return (
            self.owner.world.blocks._protocol == 2259
            and tick == self.owner.actor._tick - 1
            and self.owner.actor.input_position is position
            and self.owner.motion.velocity == velocity
            and 0 < velocity[0] * self.dx + velocity[2] * self.dz < _PLAYER_HALF_WIDTH
            and abs(position[1] - (self.eye_y - 1)) <= 0.001
            and self.shelf_start - 0.5 <= self.along(position) < self.shelf_start - 0.5 + _PLAYER_HALF_WIDTH
        )

    def entering_deck(self, ground):
        # A correction can ground the center over the bank while the rear
        # still overlaps water. Finish the stride before claiming dry support.
        position = ground[2]
        return (self.owner.actor.input_position is position
                and abs(position[1] - self.eye_y) <= 0.001
                and 0 <= self.along(position) - (self.span - 0.5) <= _PLAYER_HALF_WIDTH
                and self.dx * ground[3][0] + self.dz * ground[3][2] >= 0)

    def upper_footing(self, position):
        x, y, z = position
        if abs(y - self.eye_y) > 0.001:
            return None
        vx, _, vz = self.owner.motion.velocity
        cells = frozenset(footprint_cells(x, self.sy, z, vx / (1 - _GROUND_FRICTION), vz / (1 - _GROUND_FRICTION)))
        return cells if cells <= self.deck else None

    def bank_jump(self):
        # Walking along a submerged bed leaves the feet in water. Hold
        # jump through the rise, with only one press edge for the ascent.
        wet = not self.approach_jump and self.phase in ("jump", "air")
        hold = wet and self.phase == "air" and self.owner.actor.input_position[1] < self.eye_y
        return JumpIntent(jump_pressed=self.phase == "jump" or hold, jump_edge=not hold,
                          water_exit_height=self.eye_y if wet else None, jump_surface=self.dry_surface)

    def advance_exit(self, ground):
        """Follow the observed shelf, then transfer support to the dry bank."""
        # A stride can clear a deep pocket without ever entering swim mode.
        direct = self.bend is None and self.swim_tick is None and self.shore.deep is not None
        shallow = self.shore.deep is None or direct
        entering = self.phase in ("wade" if shallow else "rise", "await_shelf")
        actor = self.owner.actor
        can_settle = entering and actor._swimming is False and (shallow or actor._swim_metadata_tick > self.swim_confirmed)
        if can_settle:
            recent = ground is not None and ground[0] >= max(self.shelf_after, self.swim_tick or 0)
            if (recent and ground[1] and self.owner.reports.observed_ground is True
                    and (self.on_wet_shelf(ground[2]) or (not shallow and self.entering_shelf(ground)))):
                self.approach_jump = not self.on_wet_shelf(ground[2])
                actor.accept_shelf_report(ground)
                self.jump_sequence = actor._positions.sequence
                if self.held_sprint:
                    actor.steer_sprint(False)
                self.phase = "jump" if self.approach_jump else "shelf_approach"
            elif (
                self.along(actor.input_position) >= self.bed_face(self.span) - 0.001
                and (abs(actor.input_position[1] - (self.eye_y - 1)) <= 0.05
                     or self.phase == "await_shelf"
                     # Forward input into the bank can hold the player just
                     # above the bed. Release it, never infer ground contact.
                     or (recent and not ground[1] and self.reaches_wall(ground[2])
                         and self.owner.walk_recovery.settle_bank()))
            ):
                if self.held_sprint:
                    actor.steer_sprint(False)
                if not direct and recent and self.supported_at_lip(ground):
                    self.jump_sequence = actor._positions.sequence
                    self.phase = "shelf"
                else:
                    self.phase = "await_shelf"
        if self.phase == "await_shelf" and self.waiting_for_shelf >= 12:
            return self.owner.abandon("unknown", "edge_unavailable")
        if (self.shore.deep is not None and self.phase in ("wade", "submerge", "swim_start", "swim", "rise")
                and self.against_submerged_step() and self.owner.walk_recovery.settle_bank()):
            # A clipped prediction can be a full step behind the dry lip.
            # Release pressure. Only a confirmed swim exit may await footing.
            if direct or not can_settle:
                return "submerged_step"
            if self.held_sprint:
                actor.steer_sprint(False)
            self.phase, self.shelf_after = "await_shelf", actor._tick
        if self.phase in ("shelf_approach", "shelf"):
            if self.owner.actor._swimming is not False or not self.on_wet_shelf(self.owner.actor.input_position):
                return self.owner.abandon("unknown", "position_changed")
            if self.owner.actor._positions.sequence != self.jump_sequence:
                if ground is None or not ground[1] or not self.on_wet_shelf(ground[2]):
                    return self.owner.abandon("unknown", "position_changed")
                self.owner.actor.accept_shelf_report(ground)
                self.jump_sequence, self.wet_ticks = self.owner.actor._positions.sequence, 0
            if self.phase == "shelf_approach" and self.at_lip():
                self.phase = "shelf"
        if self.phase == "shelf":
            if (self.wet_ticks >= 6 and self.owner.surfaces.horizontal_speed() < _REST_SPEED
                    and math.isclose(actor._movement_speed, 0.1, abs_tol=1e-6)):
                # The server may accept the whole shelf walk without
                # correcting the predicted stop against the dry lip.
                if self.wet_origin != self.jump_sequence and (
                    ground is None or not (self.on_wet_shelf(ground[2]) or self.supported_at_lip(ground))
                ):
                    return self.owner.abandon("unknown", "edge_unavailable")
                self.phase = "jump"
        if self.phase == "air" and self.owner.actor._positions.sequence != self.jump_sequence:
            if (not self.approach_jump and ground is not None and not ground[1] and ground[0] >= self.jump_tick
                    and self.at_lip() and self.eye_y - 1 <= ground[2][1]
                    and (ground[2][1] >= self.eye_y or ground[3][1] > 0)):
                self.owner.actor.accept_bank_flight(ground)
                self.jump_sequence = self.owner.actor._positions.sequence
                return
            if ground is None or not ground[1] or ground[0] < self.jump_tick:
                return self.owner.abandon("unknown", "position_changed")
            if self.upper_footing(self.owner.actor.input_position):
                # A correction can arrest the stride just inside the bank.
                # Complete the approach if coasting would stop short.
                vx, _, vz = self.owner.motion.velocity
                coast = (vx * self.dx + vz * self.dz) / (1 - _GROUND_FRICTION)
                x, _, z = ground[2]
                if (self.along(ground[2]) + coast < self.span
                        and not self.owner.surfaces.at_center(self.landing, x + coast * self.dx, z + coast * self.dz)):
                    self.jump_sequence = self.owner.actor._positions.sequence
                    return
                self.phase = "stop"
            elif (self.approach_jump and self.owner.reports.observed_ground is True
                  and ground[2] is self.owner.actor.input_position
                  and self.on_wet_shelf(ground[2])):
                # A grounded approach may still have shallows ahead.
                # Walk the remaining shelf before the settled launch.
                self.owner.actor.accept_shelf_report(ground)
                self.approach_jump = False
                self.phase = "shelf" if self.at_lip() else "shelf_approach"
            elif not self.entering_deck(ground):
                return self.owner.abandon("unknown", "position_changed")
            self.jump_sequence = self.owner.actor._positions.sequence
        if self.phase == "air" and self.owner.motion.jump.floor is None and self.upper_footing(self.owner.actor.input_position):
            self.phase = "stop"

    def lane_check(self, reads):
        sequence = self.owner.actor._positions.sequence

        def verify(tick):
            if (self.owner.reports.pose_generation != self.generation
                    or self.owner.reports.teleport_pending is not None
                    or self.owner.actor._positions.sequence != sequence):
                raise _WalkInterrupted(self.owner.abandon("unknown", "position_changed"))
            air = self.owner.actor._navigation_air_supply()
            if not reads.current or air is None or air < 80:
                raise _WalkInterrupted(self.owner.abandon("unknown", "edge_unavailable"))

            if self.bank is not None:
                self.bank()
                self.bank = None
        return verify

    async def drive(self):
        reads = None
        shelf = None
        self.owner.travel.use_ground_velocity = True
        try:
            while True:
                result = self.owner.interrupted()
                if result is not None:
                    return result
                if (
                    self.owner.reports.pose_generation != self.generation
                    or self.owner.reports.teleport_pending is not None
                    or self.owner.actor._positions.sequence == self.owner.reports.external_motion_position_sequence
                    or not self.clear_lane(self.owner.actor.input_position)
                ):
                    return self.owner.abandon("unknown", "position_changed")
                # Reuse the same lane evidence through submission. A changed
                # cell between frames needs a fresh geometry check.
                if reads is None or not reads.current:
                    blocks = self.owner.world.blocks
                    reads = blocks.terrain_proof()
                    with blocks._track_navigation_terrain(reads):
                        current = self.graph._water_shore(self.source, self.landing, self.span)
                status = self.owner.surfaces.stance_failure(
                    None if current is None else current == self.shore,
                    self.owner.actor._standard_motion(self.owner.world.blocks, owns_sprint=self.held_sprint, owns_sneak=self.held_sneak),
                )
                if status is not None:
                    return self.owner.abandon(status, "edge_unavailable")
                air = self.owner.actor._navigation_air_supply()
                if air is None or air < 80:
                    return self.owner.abandon("unknown", "edge_unavailable")
                ground = self.owner.reports.server_grounding
                confirmed = ground is not None and ground[0] >= self.first_tick and ground[2] is self.owner.actor.position
                if (self.phase == "wade" and self.shore.deep is not None and confirmed and not ground[1]
                        and self.along(ground[2]) >= self.shore.deep - 0.5 and ground[2][1] < self.eye_y - 0.25
                        and (self.bend is not None or not self.on_wet_shelf(ground[2]))):
                    self.phase, self.source_air = "submerge", air
                if self.phase == "submerge" and self.held_sneak and air < self.source_air:
                    self.phase = "stand"
                if (
                    self.phase == "swim_start"
                    and self.swim_tick is not None
                    and (self.owner.actor._swimming is True and self.owner.actor._swim_metadata_tick >= self.swim_tick)
                ):
                    self.phase, self.swim_confirmed = "swim", self.owner.actor._swim_metadata_tick
                # At a clipped face, require native swim metadata before rising.
                if self.phase == "swim" and self.owner.actor._swimming is True and self.against_submerged_step():
                    self.phase = "rise"
                if self.bend is not None and self.phase == "swim" and self.owner.actor._swimming is not True:
                    return self.owner.abandon("unknown", "edge_unavailable")
                self.owner.walk_recovery.note_motion()
                failure = self.advance_exit(ground if confirmed else None)
                if failure is not None:
                    return failure
                # Preserve the descending shelf correction through braking.
                if (self.phase == "jump" and confirmed and not ground[1] and self.swim_confirmed is not None
                        and self.owner.world.blocks._protocol == 2259 and self.supported_at_lip(ground)):
                    shelf = ground, reads, self.owner.actor._ordinary_prediction_pose()
                if self.phase == "stop":
                    contact = self.upper_footing(self.owner.actor.input_position)
                    if self.owner.actor._positions.sequence != self.jump_sequence or not contact:
                        return self.owner.abandon("unknown", "position_changed")
                    if self.settled >= 2 and self.owner.surfaces.horizontal_speed() < _REST_SPEED:
                        if not (confirmed and ground[1] and ground[0] >= self.jump_tick
                                and ground[2] == self.owner.actor.input_position and self.upper_footing(ground[2])):
                            # Preserve coast support. The next step rechecks clearance.
                            self.owner.travel.water_footing = self.generation, self.jump_sequence, contact
                        self.owner.travel.land(self.sy)
                        if self.owner.settled_controls() and shelf is not None:
                            report, terrain, pose = shelf
                            actor = self.owner.actor
                            actor._idle_motion.commit_landing_contact(
                                self.owner.world.blocks, actor.input_position, pose, grounding=report,
                                terrain=terrain, generation=self.generation, full_footprint=True, navigation_only=True)
                        return None
                if self.owner.budget.remaining <= 2:
                    return self.owner.outcome("budget")
                forward = 1.0
                if self.phase in ("await_shelf", "shelf", "stop"):
                    forward = 0.0
                elif self.phase in ("shelf_approach", "jump", "air"):
                    forward = 0.65
                self.owner.actor._set_facing(-60.0 if self.phase == "rise" else 0.0, self.heading())
                sneak_changed = (self.phase == "submerge" and not self.held_sneak) or self.phase == "stand"
                if sneak_changed:
                    self.owner.actor.steer_sneak(self.phase == "submerge")
                    self.held_sneak = True
                if self.phase == "prime":
                    self.held_sprint = True
                    self.owner.actor.steer_sprint(True)
                if self.phase == "swim_start" and self.swim_tick is None:
                    self.owner.actor.route_signals.water_swim_tick = self.owner.actor._tick
                    self.swim_tick = await self.owner.start_swimming((0.0, forward), constrain_horizontal=self.constrain)
                else:
                    settle = (self.phase == "await_shelf" and confirmed and ground[2] is self.owner.actor.input_position
                              and ground[0] == self.owner.actor._tick - 1 and self.reaches_bed(ground))
                    tick = await self.owner.send_input(
                        FrameIntent(
                            jump=self.bank_jump(),
                            hooks=SubmissionChecks(on_transport_send=self.lane_check(reads)),
                            steering=Steering(move_vector=(0.0, forward), sneak_changed=sneak_changed),
                            ground=GroundConstraints(constrain_horizontal=self.constrain,
                                                     predict_grounded=self.phase == "stop",
                                                     walk_height=self.shelf_height if settle else None),
                        ), count_motion=forward > 0, ground_release=CONTROL_RELEASE,
                    )
                    if self.phase == "jump":
                        self.jump_tick, self.phase = tick, "air"
                if self.phase == "stand":
                    self.held_sneak, self.phase = False, "prime"
                elif self.phase == "prime":
                    self.phase = "swim_start"
                elif self.phase == "await_shelf":
                    self.waiting_for_shelf += 1
                elif self.phase == "shelf":
                    self.wet_ticks += 1
                elif self.phase == "stop":
                    self.settled += 1
                if (self.owner.cursor.partial and self.phase in ("shelf", "shelf_approach", "air", "stop")
                        and self.owner.actor._standard_ground_motion(self.owner.world.blocks)):
                    pacing = self.owner.travel.pacing
                    pacing.book_next(pacing.slot())
                    if pacing.has_slack(self.owner.planner.slice_ns):
                        preview_window(self.owner, landing=self.landing)
                    await pacing.finish()
                else:
                    await asyncio.sleep(0.05)
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "position_changed")
        finally:
            self.owner.actor.route_signals.water_swim_tick = None
            if self.owner.controls.release_input:
                # A contradicted or cancelled leap cannot drive the release
                # frames with the old predicted vertical impulse.
                if self.jump_tick is not None and self.owner.reports.pose_generation == self.generation:
                    self.owner.actor._finish_jump(keep_momentum=True)
                self.owner.travel.use_ground_velocity = False
            if self.held_sneak:
                self.owner.actor.steer_sneak(False, release_generation=self.generation)
            if self.held_sprint:
                self.owner.actor.release_sprint_key()
