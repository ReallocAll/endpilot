"""Tread contact, descent recovery and level runout on a single edge."""

from __future__ import annotations

import math

from ._movement_intent import FrameIntent, GroundConstraints, MotionOverride, Steering, SubmissionChecks
from ._movement_wire import InputReceipt
from ._route_input import can_release_input, check_pressure_step
from ._route_state import SurfaceHeight, CONTROL_RELEASE, ReleaseGeometry, RECHECK
from ._route_motion import (
    _IdleFallRelease,
    _StraightWalkUnsafe,
)
from .block_raycast import _float32
from .simulation import _AIR_FRICTION, _GROUND_FRICTION, _ICE_RETENTION, _POSE_TOLERANCE, _REST_SPEED, _jump_step
from .stair_motion import Surface, _MAX_RISE, is_stair_ascent, stair_edge, tread_direct, tread_fall_floors



class UnsafeTread(_StraightWalkUnsafe):
    pass


class TreadCrossing:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    def stopped_origin(self, source, x, z):
        owner = self.owner
        blocks = owner.world.blocks
        if blocks.terrain.ice_stance(source):
            return (owner.surfaces.at_center(source, x, z)
                    and owner.actor._supported_stop_feet(blocks, owner="navigation") is not None)
        # Braking can finish on the first dry block after ice. The same
        # owner still owes neutral input even when motion has stopped.
        return ((not owner.controls.release_input or not any(owner.motion.velocity))
                and owner.actor._supported_stationary_input(blocks, owner="navigation") is not None)

    async def run(
        self,
        source,
        run,
        *,
        platforms=(),
        arrival_goal=None,
        offset_entry=False,
        traversal=False,
    ):
        self.source = source
        self.path = run
        self.platforms = platforms
        self.arrival_goal = arrival_goal
        self.offset_entry = offset_entry
        self.surface = Surface.TRAVERSAL if traversal else Surface.TREAD
        self.landing = self.path[-1]
        self.adopted_plan = self.owner.cursor.plan
        self.columns = frozenset(cell[::2] for cell in (self.source, *self.path))
        self.tx, self.tz = self.landing[0] + 0.5, self.landing[2] + 0.5
        self.generation = self.owner.reports.pose_generation
        self.pose = self.owner.actor._ordinary_prediction_pose()
        x, self.initial_y, z = self.owner.actor.input_position
        self.contact = self.owner.actor._idle_motion.contact_at(self.owner.world.blocks)
        owner = self.owner
        if (not traversal and self.contact is None and owner.reports.observed_ground is None
                and not owner.surfaces.unreported_contact()
                and owner.actor._foot_cell(owner.actor.input_position) == source
                and self.stopped_origin(source, x, z)):
            # Bind only the current local contact. The server ground bit stays unknown.
            owner.controls.bind_contact(owner.actor._idle_motion.unreported_reference(
                owner.world.blocks, owner.actor._unreported_ground_pose(owner.world.blocks), owner.actor.input_position))
        if self.contact is not None:
            dx, dz = self.path[0][0] - self.source[0], self.path[0][2] - self.source[2]
            preceding = self.source
            height = self.initial_y - 1.62
            direction = ((dx > 0) - (dx < 0), (dz > 0) - (dz < 0))
            surface_origin = (x, height, z)
            if (
                sum(map(abs, direction)) != 1
                or not all(map(self.owner.world.blocks.terrain.cruise_stance,self.platforms))
                or self.owner.actor._foot_cell(self.contact.position) != self.source
                or not self.owner.surfaces.at_center(self.source, x, z)
                or max(map(abs, self.owner.motion.velocity)) >= _REST_SPEED
            ):
                return self.owner.abandon("unknown", "landing_unconfirmed")
            # The same bounded collision step applies to a current local
            # dry contact; raw False is not an airborne proof when that
            # contact is valid. The per-frame sweep below still checks
            # every intermediate support and both body collision orders.
            for cell in self.path:
                floor = self.surface.stance(self.owner.world.blocks, cell)
                step_x, step_z = cell[0] - preceding[0], cell[2] - preceding[2]
                span = abs(step_x) + abs(step_z)
                stairs = is_stair_ascent(preceding, cell)
                if (
                    floor is None
                    or floor is False
                    or (step_x, step_z) != (direction[0] * span, direction[1] * span)
                    or (span != 1 and not stairs)
                    or self.owner.world.graph.is_door(cell)
                    or any(plate == cell for plate, _ in self.owner.world.rules.pressure_passages)
                ):
                    return self.owner.abandon("unknown", "landing_unconfirmed")
                # Integer graph heights can hide several bounded half-step
                # contacts. A compressed staircase must retain its original
                # stair proof; an adjacent larger rise must be a real tread.
                if stairs or floor > height + _MAX_RISE:
                    target = cell[0] + .5, cell[2] + .5
                    if (stairs and stair_edge(self.owner.world.blocks, preceding, cell) is not True
                            or not stairs and not self.owner.world.graph.uses_tread(preceding, cell)):
                        return self.owner.abandon("unknown", "landing_unconfirmed")
                    proved = self.surface.sweep(self.owner.world.blocks, surface_origin, target,
                                                end_height=floor, axis_orders=True)
                    if proved is None or proved is False or proved != floor:
                        return self.owner.abandon("unknown", "landing_unconfirmed")
                height, preceding = floor, cell
                surface_origin = cell[0] + .5, floor, cell[2] + .5
        self.first_tick = owner.actor._tick
        self.drop_tick = None
        self.fall_report = self.fall_position = self.fall_contact = None
        self.fall_terrain = None
        self.committed_contact = False
        self.fall_speed = 0.0
        self.last_refinement = None
        self.yaw = math.atan2(x - self.tx, self.tz - z)
        self.owner.actor._set_facing(0.0, math.degrees(self.yaw))

        self.owner.travel.use_ground_velocity = True
        first = self.path[0]
        ice_step = (not traversal and not offset_entry and owner.unassisted_route and not owner.has_passage_permissions
                    and source[1] == first[1] and owner.world.blocks.terrain.ice_stance(source)
                    and owner.world.graph.tread_kind(first) == "snow")
        self.height = SurfaceHeight("tread",self.walk_height,
            contact_sweep=self.check_tread_contact_coast, traversal=self.surface is Surface.TRAVERSAL,
            ice_at=self.on_ice if ice_step else None)
        self.geometry = ReleaseGeometry(self.height, ice=False)
        return await self.owner.drive_supported_ground(self)

    def on_ice(self, origin):
        # Acceleration and retention belong to the support at the start
        # of the tick. The leading foot can climb before the center crosses.
        return (abs(origin[1] - 1.62 - self.source[1]) <= _POSE_TOLERANCE
                and self.owner.actor._foot_cell(origin) == self.source
                and self.owner.world.blocks.terrain.ice_stance(self.source))

    def sweep_height(self, origin, next_x, next_z, *, end_height=None, contact_walk=False):
        x, eye_y, z = origin
        if self.owner.reports.pose_generation != self.generation or self.owner.reports.teleport_pending is not None:
            raise UnsafeTread("unknown")
        if not all(map(self.owner.world.blocks.terrain.cruise_stance, self.platforms)):
            raise UnsafeTread("unknown")
        footing = (
            self.surface.footing(self.owner.world.blocks, (x, eye_y - 1.62, z))
            if contact_walk
            else self.owner.surfaces.tread_contact(traversal=self.surface is Surface.TRAVERSAL)
        )
        if footing is False or footing is None:
            raise UnsafeTread("unknown")
        level = self.surface.sweep(
            self.owner.world.blocks,
            (x, footing, z),
            (next_x, next_z),
            end_height=end_height,
            axis_orders=(
                self.surface is Surface.TRAVERSAL or self.offset_entry or contact_walk or bool(self.platforms) or self.owner.reports.observed_ground is None
            ),
        )
        if level is False or level is None:
            raise UnsafeTread("unknown" if level is None else "unreachable")
        return level + 1.62

    def walk_height(self, next_x, next_z, *, end_height=None):
        return self.sweep_height(
            self.owner.actor.input_position,
            next_x,
            next_z,
            end_height=end_height,
            contact_walk=self.owner.actor._idle_motion.contact_at(self.owner.world.blocks) is not None,
        )

    def coast_end(self, origin, proposal):
        # Assume the lower ice drag through the whole stop. Reaching the
        # snow sooner can only shorten the actual neutral coast.
        drag = _ICE_RETENTION if self.height.ice_at and self.on_ice(origin) else _GROUND_FRICTION
        return tuple(origin[axis] + (proposal[axis] - origin[axis]) / (1 - drag) for axis in (0, 2))

    def check_coast(self, origin, proposal):
        self.walk_height(*self.coast_end(origin, proposal))

    def check_tread_contact_coast(self, origin, proposal):
        height = self.sweep_height(origin, proposal[0], proposal[2], contact_walk=True)
        if abs(height - proposal[1]) > _POSE_TOLERANCE:
            raise UnsafeTread("unknown")
        self.sweep_height(origin, *self.coast_end(origin, proposal), contact_walk=True)
        if self.owner.world.rules.pressure_passages:
            check_pressure_step(self.owner, origin, proposal, acquire=False)

    def commit_fall_contact(self):
        """Rejoin the normal route at its physically completed prefix."""
        cursor = self.owner.cursor
        plan = self.owner.cursor.plan
        if (
            not self.committed_contact or self.fall_contact is None
            or plan is None or plan is not self.adopted_plan
            or self.landing != self.path[-1]
            or tuple(cursor.route or ())[:len(self.path)] != tuple(self.path)
            or cursor.terrain_prefix or cursor.action is not None
            or self.owner.controls.release_input or self.owner.motion.unconfirmed_ground_release_tick is not None
        ):
            return False
        return self.owner.actor._idle_motion.commit_landing_contact(
            self.owner.world.blocks, self.fall_position, self.pose,
            grounding=self.fall_report, terrain=self.fall_terrain, generation=self.generation,
        )

    async def settle_rise(self, correction):
        """Release an interrupted fractional rise before replanning from observed contact."""
        run = self.owner
        actor, graph = run.actor, run.world.graph
        level = self.source[1]
        if (not run.unassisted_route or run.has_passage_permissions
                or run.goal_spec.pickup is not None or run.goal_spec.follow_wake is not None
                or not run.controls.release_input or run.controls.geometry.height is not self.height
                or correction[2] is not actor.input_position or not all(map(math.isfinite, correction[3]))
                or not self.initial_y < correction[2][1] <= level + 1.62 + _MAX_RISE
                or graph.tread_kind(actor._foot_cell(correction[2])) is None):
            return run.abandon("unknown", "position_changed")

        # A long slope can have several independent rises. Never repeat
        # the hold at the same correction cell, even after a new plan.
        cell = actor._foot_cell(correction[2])
        if cell in run.interrupted_treads:
            return run.abandon("unknown", "position_changed")
        run.interrupted_treads.add(cell)

        def current():
            return (can_release_input(run) and run.budget.fits(2)
                    and not actor._stop_requested and not actor._closing and not actor._server_disconnected
                    and run.reports.pose_generation == self.generation and run.reports.teleport_pending is None
                    and actor._positions.sequence != run.reports.external_motion_position_sequence
                    and actor._ordinary_prediction_pose() == self.pose and actor._standard_ground_motion(graph.blocks))

        def landing(cell):
            if (cell[1] == level and cell[::2] in self.columns and graph.in_bounds(cell)
                    and actor._navigation_start_status(graph, cell) is None):
                return cell
            return None

        # The footprint can graze the next layer twice while coasting.
        # Only a new airborne report justifies another second of holds.
        # Reserve two inputs for cleanup in either case.
        run.airborne_walk_recovery = True
        release_tick = actor._tick
        landed = await actor._settle_unexpected_walk_correction(
            graph.blocks, frames=min(20, run.budget.remaining - 2), current=current,
            landing=landing, send_hold=run.release_frame,
        )
        latest = run.reports.server_grounding
        if (landed is None and latest is not None and latest[0] >= release_tick
                and not latest[1] and latest[2] is actor.input_position and current()
                and actor._foot_cell(latest[2]) == cell and latest[2] != correction[2]):
            landed = await actor._settle_unexpected_walk_correction(
                graph.blocks, frames=min(20, run.budget.remaining - 2), current=current,
                landing=landing, send_hold=run.release_frame, release_tick=release_tick,
            )
        if actor._stop_requested:
            return run.outcome("stopped")
        if landed is None or not run.settled_controls():
            return run.abandon("unknown", "position_changed")
        run.controls.clear_surface(direct=False)
        run.controls.bind_contact(None)
        run.travel.reset_walk()
        run.travel.land(level)
        return "position_changed"

    async def follow_fall(self, x, eye_y, z, end, settled_at_end):
        correction = self.owner.reports.server_grounding
        if (
            self.surface is Surface.TRAVERSAL
            or correction is None
            or correction[0] < (self.first_tick if self.drop_tick is None else self.drop_tick)
            or correction[1]
            or correction[2] is not self.owner.actor.position
            or self.owner.reports.pose_generation != self.generation
            or self.pose is None
            or self.owner.actor._ordinary_prediction_pose() != self.pose
            or self.owner.reports.teleport_pending is not None
            or self.owner.motion.jump.floor is not None
            or self.owner.motion.pending_landing is not None
            or not self.owner.actor._standard_ground_motion(self.owner.world.blocks)
            or not all(map(math.isfinite, self.owner.actor.input_position))
            or (math.floor(x), math.floor(z)) not in self.columns
        ):
            return self.owner.abandon("unknown", "position_changed")
        if not all(map(self.owner.world.blocks.terrain.cruise_stance, self.platforms)):
            return self.owner.abandon("unknown", "edge_unavailable")
        if self.drop_tick is None:
            return await self.settle_rise(correction)
        if correction is not self.fall_report:
            _, _, position, velocity = correction
            if (
                position is not self.owner.actor.input_position
                or not all(map(math.isfinite, velocity))
                or velocity[1] > 0
            ):
                return self.owner.abandon("unknown", "position_changed")
            self.fall_report, self.fall_position = correction, position
            self.fall_speed, self.fall_contact = velocity[1], None
            self.fall_terrain = self.owner.world.blocks.terrain_proof()
            self.committed_contact = False
        elif self.owner.actor.input_position is not self.fall_position:
            return self.owner.abandon("unknown", "position_changed")

        def safe_fall_floors(next_x, next_z):
            floors = tread_fall_floors(
                self.owner.world.blocks, (x, eye_y - 1.62, z), (next_x, next_z), falling_to=min(self.initial_y - 1.62, end)
            )
            if floors is None or floors is False:
                raise UnsafeTread("unknown")
            return floors

        def fall_height(next_x, next_z):
            if (math.floor(next_x), math.floor(next_z)) not in self.columns:
                raise UnsafeTread("unknown")
            _, floor = safe_fall_floors(next_x, next_z)
            next_y, self.fall_speed = _jump_step(eye_y, floor + 1.62, self.fall_speed)
            self.fall_contact = floor if next_y == floor + 1.62 else None
            if self.fall_contact is not None:
                _, self.fall_speed = _jump_step(next_y, next_y, 0.0)
            return next_y

        grounded = (
            self.fall_contact is not None and Surface.TREAD.footing(self.owner.world.blocks, (x, eye_y - 1.62, z)) == self.fall_contact
        )
        if grounded and settled_at_end and self.commit_fall_contact():
            # The physical result advances the adopted prefix; goal matching
            # and the next route phase belong to the normal arrival driver.
            return None
        if self.owner.budget.remaining <= 0:
            return self.owner.outcome("budget")
        directions = (0.0, 0.0)
        if grounded and math.hypot(self.tx - x, self.tz - z) >= 0.05:
            if tread_direct(self.owner.world.blocks, (x, self.fall_contact, z), self.landing) is not True:
                return self.owner.abandon("unknown", "edge_unavailable")
            directions = self.owner.actor._ground_target_directions(self.tx - x, self.tz - z, self.yaw)
            if directions is None:
                return self.owner.abandon("unknown", "position_changed")
        moving = max(map(abs, directions)) > 0.01
        receipt = InputReceipt()

        def check_fall_coast(origin, proposal):
            dx, dz = proposal[0] - x, proposal[2] - z
            drag_loss = 1 - _GROUND_FRICTION
            low, _ = safe_fall_floors(x + dx / drag_loss, z + dz / drag_loss)
            if low < self.fall_contact:
                coast = 1 + _GROUND_FRICTION / (1 - _AIR_FRICTION)
                safe_fall_floors(x + dx * coast, z + dz * coast)

        height = fall_height
        validate = check_fall_coast if moving else None
        handoff = None
        proposal_position = None
        dx, dz = self.landing[0] - self.source[0], self.landing[2] - self.source[2]
        forward = ((dx > 0) - (dx < 0), (dz > 0) - (dz < 0))

        def check_fall_submission(origin, proposal):
            nonlocal handoff, proposal_position
            if validate is not None:
                with self.owner.world.blocks._track_navigation_terrain(self.fall_terrain):
                    validate(origin, proposal)
            proposal_position = proposal
            if (
                not any(directions)
                and not grounded
                and self.fall_contact is None
                and proposal[1] < origin[1]
                and end <= self.initial_y - 1.62
                and sum(map(abs, forward)) == 1
            ):
                handoff = proposal

        def checked_height(next_x, next_z):
            with self.owner.world.blocks._track_navigation_terrain(self.fall_terrain):
                return height(next_x, next_z)

        slot = self.owner.travel.pacing.slot()
        try:
            await self.owner.send_input(FrameIntent(
                      override=MotionOverride(tread_fall=True),
                      steering=Steering(move_vector=directions),
                      ground=GroundConstraints(walk_height=checked_height, predict_grounded=grounded),
                      hooks=SubmissionChecks(validate_step=check_fall_submission),
                  ), count_motion=moving, receipt=receipt, ground_release=CONTROL_RELEASE if moving else None)
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "edge_unavailable")
        if receipt.confirmed and not moving:
            self.owner.settled_controls()
        if self.owner.reports.server_grounding is self.fall_report and self.owner.actor.position is self.fall_report[2]:
            self.fall_position = self.owner.actor.input_position
            if (
                proposal_position is not self.fall_position
                or not self.fall_terrain.current
                or self.owner.actor._ordinary_prediction_pose() != self.pose
            ):
                self.committed_contact = False
            elif not grounded and self.fall_contact is not None and not moving and self.fall_position[1] < eye_y:
                # Only the successful frame that clips onto the tread establishes contact.
                self.committed_contact = True
            if handoff is self.fall_position and self.owner.actor._ordinary_prediction_pose() == self.pose:
                vx, _, vz = self.owner.motion.velocity
                self.owner.actor._idle_motion.retain_release(_IdleFallRelease(
                    handoff,
                    (vx, self.fall_speed, vz),
                    self.pose,
                    self.fall_report,
                    end,
                    self.columns,
                    forward,
                ))
        await self.owner.finish_supported_frame(slot,receipt)

    async def step(self):
        x, eye_y, z = self.owner.actor.input_position
        end = self.surface.stance(self.owner.world.blocks, self.landing)
        if end is None or end is False:
            return "edge_unavailable"
        # The contact frame still carries the displacement onto the tread.
        settled_at_end = (
            math.hypot(x - self.tx, z - self.tz) < 0.05
            and abs(eye_y - end - 1.62) < 0.005
            and self.owner.surfaces.horizontal_speed() < _REST_SPEED
            and self.owner.motion.velocity[1] == 0.0
        )
        if self.owner.reports.teleport_pending is not None and self.owner.reports.observed_ground is True:
            if self.owner.budget.remaining <= 0:
                return self.owner.outcome("budget")
            receipt = InputReceipt()
            slot = self.owner.travel.pacing.slot()
            await self.owner.send_input(FrameIntent(), receipt=receipt)
            await self.owner.finish_supported_frame(slot,receipt)
            return RECHECK
        if self.owner.reports.observed_ground is False and self.owner.actor._idle_motion.contact_at(self.owner.world.blocks) is None:
            result = await self.follow_fall(x, eye_y, z, end, settled_at_end)
            return RECHECK if result is None else result
        refining = False
        try:
            if not math.isclose(self.height(self.tx, self.tz, end_height=end), end + 1.62, abs_tol=0.005):
                raise UnsafeTread("unreachable")
            if settled_at_end:
                if self.owner.controls.release_input:
                    if not await self.owner.settle_supported_ground():
                        return self.owner.outcome("budget")
                    return RECHECK
                if (
                    self.arrival_goal is None
                    or self.owner.world.graph.check_goal(self.arrival_goal, self.landing, eye=(x, eye_y, z))[0] is True
                ):
                    self.owner.travel.accepted_level = self.landing[1]
                    self.owner.controls.clear_surface(retain_sweep=True)
                    return None
                settled_xy = _float32(x), _float32(z)
                if settled_xy == self.last_refinement:
                    return self.owner.abandon("unknown", "goal_unmatched")
                self.last_refinement = settled_xy
                refining = True
            if self.owner.budget.remaining <= 0:
                return self.owner.outcome("budget")
            ice = self.height.ice_at is not None and self.on_ice(self.owner.actor.input_position)
            directions = self.owner.actor._ground_target_directions(self.tx - x, self.tz - z, self.yaw, ice_cruise=ice)
            if directions is None:
                raise UnsafeTread("unknown")
            dropped = False

            def validate(origin, proposal):
                nonlocal dropped
                if self.owner.actor._idle_motion.contact_at(self.owner.world.blocks) is None:
                    self.check_coast(origin, proposal)
                if self.offset_entry or self.surface is Surface.TRAVERSAL and self.owner.world.rules.pressure_passages:
                    try:
                        check_pressure_step(self.owner, origin, proposal, acquire=False)
                    except _StraightWalkUnsafe:
                        raise UnsafeTread("unknown") from None
                dropped = proposal[1] < origin[1] - 0.005
                if refining and all(_float32(origin[axis]) == _float32(proposal[axis]) for axis in (0, 2)):
                    raise UnsafeTread("unknown")

            geometry = (ReleaseGeometry(self.height, ice=True, direct=True, walkoff=True, stationary_control=True)
                        if ice else self.geometry)
            receipt = await self.owner.supported_frame(
                directions, FrameIntent(ground=GroundConstraints(walk_height=self.height, ice_cruise=ice)), validate, geometry)
            if dropped and self.drop_tick is None:
                self.drop_tick = receipt.tick
        except UnsafeTread as error:
            return (
                self.owner.abandon("unknown", "goal_unmatched")
                if refining
                else self.owner.abandon(str(error), "edge_unavailable")
            )
        except _StraightWalkUnsafe:
            return self.owner.abandon("unknown", "edge_unavailable")
        return RECHECK
