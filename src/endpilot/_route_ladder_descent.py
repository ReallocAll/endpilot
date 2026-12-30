"""Ladder descent, lower-rung corrections and apron support evidence."""

from __future__ import annotations
from .navigation_terrain_facts import footprint_cells
from ._route_input import release_sprint

import asyncio
import math
from functools import partial
from itertools import islice

from ._route_state import CONTROL_RELEASE
from ._movement_intent import FrameIntent, GroundConstraints, JumpIntent, Steering, SubmissionChecks
from ._route_motion import (
    _LADDER_DESCENT_HOLD_FRAMES,
    _LADDER_DESCENT_PHASE_FRAMES,
    _LADDER_SETTLE_FRAMES,
    _block_column,
    _StraightWalkUnsafe,
    _walking_footprint,
)
from .navigation import _LADDER_STRIDE
from ._navigation_goals import _ladder_descent_geometry
from .simulation import (
    _AIR_FRICTION,
    _REST_SPEED,
)



class LadderDescent:
    """Keep rung reports and the verified floor sample through the step onto the apron."""

    def __init__(self,owner):
        self.owner=owner

    async def run(self, source, landing):
        self.source = source
        self.landing = landing
        self.ladder = _ladder_descent_geometry(self.source, self.landing)
        sx, self.sy, sz = self.source
        self.ly = self.landing[1]
        self.yaw = math.atan2(-self.ladder.dx, self.ladder.dz)
        self.heading = math.degrees(self.yaw)
        self.align_x, self.align_z = sx + 0.5 + 0.28 * self.ladder.dx, sz + 0.5 + 0.28 * self.ladder.dz
        self.exit_edge = 1 - _LADDER_STRIDE
        self.top_eye, self.bottom_eye = self.sy + 1.62, self.ly + 1.62
        self.rung_columns = frozenset({(self.ladder.rung_x, self.ladder.rung_z)})
        self.rung_cell, self.apron = self.ladder.at(0, self.ly), self.ladder.at(-1, self.ly)
        self.step_cells = (self.rung_cell, self.apron)
        self.phase, self.frames = "align", 0
        self.hold_tick = self.lower_tick = self.step_tick = None
        self.floor_sample = None
        self.hold_height = self.first_lowering = self.last_lowering = None
        self.last_lowering_tick = None
        self.lowering_step = 0.0
        self.grounded = self.invalidated = self.owns_sneak = self.step_submitted = False

        # Each additional rung takes about five ticks plus time for a correction.
        self.lower_frames = 41 + 6 * (self.sy - self.ly - 4)
        minimum_ticks = (
            _LADDER_DESCENT_PHASE_FRAMES["approach"]
            + _LADDER_DESCENT_HOLD_FRAMES
            + self.lower_frames
            + 12
            + _LADDER_SETTLE_FRAMES
        )
        if not self.owner.budget.fits(minimum_ticks):
            return self.owner.outcome("budget")
        return await self.drive()

    def observed_floors(self, cells):
        return tuple(
            self.owner.world.blocks.observed_block((x, y - 1, z), layer=layer) for x, y, z in cells for layer in (0, 1)
        )

    def stage(self, next_phase):
        self.phase, self.frames = next_phase, 0

    def in_rung(self, position):
        x, y, z = position
        lateral, forward = self.ladder.offsets(x, z)
        return abs(lateral) <= 0.18 and 0.06 <= forward <= 0.62 and self.bottom_eye < y < self.top_eye - 0.03

    def at_base(self, position):
        x, y, z = position
        lateral, forward = self.ladder.offsets(x, z)
        return (
            abs(lateral) <= 0.18
            and 0 <= forward <= 0.65
            and abs(y - self.bottom_eye) < 0.04
            and _block_column(x, z) in self.rung_columns
        )

    def on_step_cells(self, position):
        x, y, z = position
        lateral, forward = self.ladder.offsets(x, z)
        # Keep the body on the exposed half of the rung and its adjacent floor.
        return (
            abs(y - self.bottom_eye) < 0.04
            and abs(lateral) <= 0.18
            and forward <= 0.5
            and _walking_footprint(self.ly, x, z).issubset(self.step_cells)
        )

    def at_bottom(self, position):
        return self.at_base(position) or (self.step_tick is not None and self.on_step_cells(position))

    def check_step_off(self, origin, proposal, *, driving=False):
        coast_x = (proposal[0] - origin[0]) / (1 - _AIR_FRICTION)
        coast_z = (proposal[2] - origin[2]) / (1 - _AIR_FRICTION)
        coast_end = (origin[0] + coast_x, proposal[1], origin[2] + coast_z)
        if (
            self.owner.world.blocks._dry_full_support(self.ladder.at(0, self.ly - 1), ordinary_friction=True) is not True
            or not self.owner.world.blocks.terrain.cruise_stance(self.apron)
            or not self.on_step_cells(origin)
            or not self.on_step_cells(coast_end)
            or not set(footprint_cells(origin[0], self.ly, origin[2], coast_x, coast_z)).issubset(self.step_cells)
        ):
            raise _StraightWalkUnsafe
        if driving and self.step_tick is None:
            self.step_tick = self.owner.actor._tick

    def floor_sample_is_current(self):
        descent, generation, pose_revision, floors = self.floor_sample
        return (
            self.owner.reports.server_grounding is descent
            and self.owner.actor.position is descent[2]
            and self.owner.reports.observed_ground is False
            and self.owner.reports.pose_generation == generation
            and self.owner.reports.prediction_pose_revision == pose_revision
            and self.observed_floors(self.step_cells) == floors
        )

    def stepped_onto_apron(self, position):
        descent, generation, pose_revision, _ = self.floor_sample
        vx, vy, vz = self.owner.motion.velocity
        x, y, z = position
        if (
            vy
            or abs(y - self.bottom_eye) > 0.001
            or any(
                cell != self.apron
                for cell in footprint_cells(x, self.ly, z, vx / (1 - _AIR_FRICTION), vz / (1 - _AIR_FRICTION))
            )
        ):
            return False

        # Continue on the checked apron and the dry flat prefix of this plan.
        deck = [self.ladder.at(step, self.ly) for step in range(-1, -_LADDER_STRIDE, -1)]
        if not all(map(self.owner.world.blocks.terrain.cruise_stance, deck)):
            return False
        for cell in islice(self.owner.cursor.route, 1, None):
            if (
                cell[1] != self.ly
                or self.owner.world.graph._ladder_deck_cell(cell) is not True
                or not self.owner.world.blocks.terrain.cruise_stance(cell)
                or sum(abs(a - b) for a, b in zip(cell, deck[-1])) != 1
            ):
                break
            deck.append(cell)
        checked_cells = (self.rung_cell, *deck)
        checked_floors = self.observed_floors(checked_cells)
        revision = self.owner.world.blocks._navigation_revision
        valid = True

        def still_supported():
            nonlocal revision, valid
            if not self.owner.dimension_is_current() or self.owner.reports.prediction_pose_revision != pose_revision:
                return False
            if valid and revision != self.owner.world.blocks._navigation_revision:
                valid = self.observed_floors(checked_cells) == checked_floors and all(
                    self.owner.world.graph._ladder_deck_cell(cell) is True for cell in deck
                )
                revision = self.owner.world.blocks._navigation_revision
            return valid

        # This witness belongs to this navigation action. The last raw position and
        # grounding remain the actual ladder correction until another report arrives.
        self.owner.travel.ladder_deck = (self.ly, deck, descent, generation, still_supported)
        return True

    def observe(self, tick, on_ground, position, vertical_delta):
        if self.phase in ("exit", "settle"):
            return
        if self.invalidated or self.hold_tick is None or (tick is not None and tick < self.hold_tick):
            return
        if self.lower_tick is None or (tick is not None and tick < self.lower_tick):
            if tick is None:
                if self.hold_height is not None and (on_ground is True or not self.in_rung(position)):
                    self.invalidated = True
            elif on_ground or not self.in_rung(position):
                self.invalidated = True
            elif self.hold_height is None:
                self.hold_height = position[1]
            # Stock can report a delta of -0.0784 while stationary on the ladder.
            elif self.hold_height - position[1] > 0.05 and vertical_delta < -0.10:
                self.invalidated = True
            return

        # Every own position constrains the descent, including reports without a contact bit.
        on_ladder, at_landing = self.in_rung(position), self.at_bottom(position)
        if not (on_ladder or at_landing) or (on_ground is True and not at_landing):
            self.invalidated = True
            return
        if on_ground is False or not at_landing:
            self.grounded = False
        if tick is None:
            return
        if on_ground:
            self.grounded = (
                self.first_lowering is not None
                and self.first_lowering - self.last_lowering >= 0.45
                and (self.at_base(position) or (self.step_tick is not None and tick >= self.step_tick))
            )
        elif on_ladder:
            height = position[1]
            self.lowering_step = (
                (height - self.last_lowering) / (tick - self.last_lowering_tick)
                if self.last_lowering_tick is not None and vertical_delta < 0 and height < self.last_lowering
                else 0.0
            )
            self.last_lowering, self.last_lowering_tick = height, tick
            if self.first_lowering is None:
                self.first_lowering = self.last_lowering

    async def drive(self):
        self.owner.travel.use_ground_velocity = True
        try:
            with self.owner.actor.route_signals.track_position(self.observe):
                return await self._drive_observed()
        finally:
            if self.owns_sneak:
                self.owner.actor.steer_sneak(False)
                self.owner.controls.release_sneak = True

    async def _drive_observed(self):
        while True:
            result = self.owner.interrupted()
            if result is not None:
                return result
            clear_edge = self.owner.world.graph.ladder_edge(self.source, self.landing)
            if self.phase == "align" and clear_edge is True and self.owner.budget.remaining > 0 and self.owner.surfaces.recoverable_sprint():
                corridor = self.owner.world.graph.ladder_deck(self.source, self.ladder.dx, self.ladder.dz)
                if not corridor:
                    return self.owner.abandon("unknown", "edge_unavailable")
                try:
                    # The previous walking input can clear the stock boost before this neutral is processed.
                    await release_sprint(self.owner,corridor, FrameIntent(), last_walk_tick=self.owner.actor._tick - 1)
                except _StraightWalkUnsafe:
                    return self.owner.abandon("unknown", "edge_unavailable")
                continue
            status = self.owner.surfaces.stance_failure(
                clear_edge, self.owner.actor._standard_ground_motion(self.owner.world.blocks, owns_sneak=self.owns_sneak)
            )
            if status is not None:
                return self.owner.abandon(status, "edge_unavailable")
            if self.invalidated:
                return self.owner.abandon("unreachable", "position_changed")
            if self.phase != "align" and self.owner.reports.teleport_pending is not None:
                return self.owner.abandon("unknown", "position_changed")

            predicted = self.owner.actor.input_position
            x, y, z = predicted
            lateral, forward = self.ladder.offsets(x, z)
            resting = max(abs(self.owner.motion.velocity[0]), abs(self.owner.motion.velocity[2])) < _REST_SPEED
            directions = (0.0, 0.0)
            if self.phase == "align":
                if (
                    not self.owner.actor._at_standing_height(self.sy)
                    or self.owner.reports.observed_ground is False
                    or abs(lateral) > 0.20
                    or not 1.30 <= forward <= 2.20
                ):
                    return self.owner.abandon("unknown", "position_changed")
                if self.owner.reports.teleport_pending is None and not self.owner.motion.jump_was_pressed:
                    if resting and abs(lateral) <= 0.02 and 1.70 <= forward <= 1.92:
                        self.stage("approach")
                    else:
                        directions = self.owner.actor._ground_target_directions(self.align_x - x, self.align_z - z, self.yaw)
                        if directions is None:
                            return self.owner.abandon("unknown", "edge_unavailable")
            if self.phase == "approach":
                if abs(lateral) > 0.18 or y < self.bottom_eye or forward < 0.20:
                    return self.owner.abandon("unreachable", "position_changed")
                if forward <= 0.33:
                    # Brake on submitted position. The first airborne correction
                    # can arrive after the first neutral sneak frame.
                    self.hold_tick = self.owner.actor._tick
                    self.stage("hold")
                else:
                    directions = (0.0, -0.15)
            if self.phase == "hold" and self.frames >= _LADDER_DESCENT_HOLD_FRAMES and self.hold_height is not None:
                if not self.in_rung(self.owner.actor.position) or self.owner.reports.observed_ground is not False:
                    return self.owner.abandon("unknown", "edge_unavailable")
                self.lower_tick = self.owner.actor._tick
                self.stage("lower")
            if self.phase == "lower" and self.grounded:
                if (
                    not self.owner.reports.observed_ground
                    or not self.at_bottom(self.owner.actor.position)
                    or not self.at_bottom(predicted)
                ):
                    return self.owner.abandon("unknown", "edge_unavailable")
                self.stage("exit")
            if self.phase == "lower" and self.floor_sample is not None:
                if not self.floor_sample_is_current():
                    return self.owner.abandon("unknown", "position_changed")
                if self.step_submitted and self.stepped_onto_apron(predicted):
                    self.owner.travel.accepted_level = self.ly
                    return None
            if self.phase in ("exit", "settle"):
                if (
                    self.owner.reports.observed_ground is not True
                    or not self.owner.actor._at_standing_height(self.ly)
                    or abs(lateral) > 0.18
                    or not self.exit_edge + 0.30 <= forward <= 0.65
                ):
                    return self.owner.abandon("unreachable", "position_changed")
                if self.phase == "exit":
                    if forward <= self.exit_edge + 0.80:
                        self.stage("settle")
                    else:
                        directions = (0.0, -0.65)
                if self.phase == "settle" and self.frames >= _LADDER_SETTLE_FRAMES and resting:
                    self.owner.travel.accepted_level = self.ly
                    self.owner.settled_controls()
                    return None

            if self.owner.budget.remaining <= 0:
                return self.owner.outcome("budget")
            frame_limit = self.lower_frames if self.phase == "lower" else _LADDER_DESCENT_PHASE_FRAMES[self.phase]
            if self.frames >= frame_limit:
                return self.owner.abandon("unknown", "edge_unavailable")
            sneak_changed = self.frames == 0 and self.phase in ("hold", "lower")
            if sneak_changed:
                self.owner.actor.steer_sneak(self.phase == "hold")
                self.owns_sneak = True
            self.owner.actor._set_facing(0.0, self.heading)
            step_off = (
                self.phase == "lower"
                and self.floor_sample is not None
                and (
                    self.step_tick is not None
                    or (
                        self.lowering_step < 0
                        and self.first_lowering - self.last_lowering >= 0.45
                        and self.owner.reports.observed_ground is False
                        and self.in_rung(self.owner.actor.position)
                        and abs(y - self.bottom_eye) <= 0.001
                        and self.on_step_cells(predicted)
                    )
                )
            )
            if step_off:
                directions = (0.0, -0.65)
            moving = max(map(abs, directions)) > 0.01
            walk_height = validate = None
            floor_candidate = None
            if step_off:
                validate = partial(self.check_step_off, driving=True)
            elif (
                self.phase == "lower"
                and self.owner.reports.observed_ground is False
                and self.lowering_step < 0
                and self.bottom_eye < y < self.bottom_eye + 1
                and self.in_rung(predicted)
            ):
                # Keep the observed descent moving through the last rung without projecting an exit.
                next_height = max(self.bottom_eye, y + self.lowering_step)
                walk_height = lambda x, z: next_height
                descent = self.owner.reports.server_grounding
                if (
                    next_height == self.bottom_eye
                    and descent is not None
                    and descent[0] == self.last_lowering_tick
                    and self.owner.actor.position is descent[2]
                    and self.owner.actor._positions.sequence != self.owner.reports.external_motion_position_sequence
                ):
                    floor_candidate = (
                        descent,
                        self.owner.reports.pose_generation,
                        self.owner.reports.prediction_pose_revision,
                        self.observed_floors(self.step_cells),
                    )

                def validate(_origin, proposal):
                    if not (self.in_rung(proposal) or self.at_base(proposal)):
                        raise _StraightWalkUnsafe

            try:
                await self.owner.send_input(FrameIntent(
                          jump=JumpIntent(landing_target=(self.ly, self.rung_columns) if self.phase == 'approach' and self.frames == 0 else None),
                          steering=Steering(move_vector=directions, sneak_changed=sneak_changed),
                          ground=GroundConstraints(walk_height=walk_height),
                          hooks=SubmissionChecks(validate_step=validate),
                      ), ground_release=CONTROL_RELEASE if moving else None)
                if step_off:
                    self.step_submitted = True
                elif floor_candidate is not None and abs(self.owner.actor.input_position[1] - self.bottom_eye) <= 0.001:
                    self.floor_sample = floor_candidate
            except _StraightWalkUnsafe:
                if not step_off:
                    return self.owner.abandon("unknown", "position_changed")
                try:
                    # The next drive frame or its coast would leave the checked apron.
                    await self.owner.send_input(FrameIntent(steering=Steering(move_vector=(0.0, 0.0)), hooks=SubmissionChecks(validate_step=self.check_step_off)))
                except _StraightWalkUnsafe:
                    return self.owner.abandon("unknown", "position_changed")
                moving = False
            if sneak_changed and self.phase == "lower":
                self.owns_sneak = False
            self.frames += 1
            await asyncio.sleep(0.05)
