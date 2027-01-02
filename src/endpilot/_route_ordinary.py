"""Execute an ordinary transition against observed support and corrections."""

from __future__ import annotations
from ._movement_intent import FrameIntent, JumpIntent, MotionOverride, Steering, SubmissionChecks
from ._route_input import can_release_input

import asyncio
import math
from typing import Literal
from contextlib import nullcontext
from dataclasses import dataclass, replace

from ._route_state import RECHECK, GroundSweep, ReleaseGeometry
from ._route_arrival import ROLLING_LANDING, rolling_departure
from ._movement_wire import InputReceipt
from ._movement_types import _wrap_yaw
from ._route_contracts import _input_release_outcome

from ._route_motion import _PredictedDescent, _StraightWalkUnsafe, _walking_footprint
from .navigation import NavigationResult
from ._navigation_goals import _is_gap_jump
from .simulation import (
    _is_diagonal_rise, _is_dry_ledge_drop, _runout,
    _POSE_TOLERANCE,
    _REST_SPEED,
    PlayerSimulationControls,
    PlayerSimulationState,
    _axial_drop_coast,
    _capture_pose,
    _ordinary_coast,
    _ordinary_ground_profile,
    _simulate_dry_step,
)


def _landed(before, after):
    return not before.on_ground and after.on_ground and after.feet_position[1] < before.feet_position[1]


@dataclass(slots=True)
class _CorrectedCoast:
    """The new server anchor and the frames that actually landed and stopped it."""

    grounding: tuple
    observation: object
    pose: tuple
    terrain: object
    position: tuple
    landing: InputReceipt | None = None
    neutral: InputReceipt | None = None

    def advance(self, before, after, position, receipt):
        self.position = position
        if self.landing is not None:
            self.neutral = receipt
        elif _landed(before, after):
            self.landing = receipt

    @property
    def needs_neutral(self):
        return self.landing is not None and self.neutral is None


class OrdinaryCrossing:
    """Evidence for a single traversal. Discard on departure from this edge."""

    def __init__(self,owner):
        self.owner=owner

    @property
    def supported_hop(self):
        return self.launch in ("supported_rise", "supported_hop")

    async def run(
        self,
        edge,
        landing,
        *,
        axial_source=None,
        departure=None,
        launch: Literal["ordinary", "contact_rise", "contact_gap", "supported_rise", "supported_drop", "supported_hop"] = "ordinary",
        contact_drop=None,
        snow_reads=None,
    ):
        self.snow_reads = snow_reads
        self.edge = edge
        self.landing = landing
        self.axial_source = axial_source
        self.departure = departure
        # All supported hops check the flight and coast from the actual
        # takeoff. Only a level gap can include a grounded run-up.
        self.launch = launch
        self.contact_hop = (launch in ("contact_rise", "contact_gap", "supported_rise", "supported_hop")
                            or (self.owner.goal_spec.pickup_descent and edge.kind == "jump"
                                and self.owner.reports.observed_ground is True))
        self.gap_runup = launch == "contact_gap"
        if launch == "supported_hop":
            source = self.owner.actor._foot_cell(self.owner.actor.input_position)
            graph = self.owner.world.graph
            self.gap_runup = graph.allow_gap and _is_gap_jump(source, landing)
            drop = (graph.allow_short_descent and source[1] - landing[1] == 1
                    and self.owner.actor._adjacent_contact_jump(source, landing))
            if edge.kind != "jump" or departure is None or not (self.gap_runup or drop):
                return "landing_unconfirmed"
        self.contact = self.owner.actor._idle_motion.contact_at(self.owner.world.blocks)
        self.contact_drop = contact_drop is not None
        # A snow descent uses the observed tread heights for its coast.
        # Keep the axial runout and descent receipt for integer landings.
        source = self.owner.cursor.anchor if snow_reads is not None else self.axial_source
        if self.contact_drop and (
            self.contact is not contact_drop
            or self.edge.kind != "drop" or source is None or self.departure is None
            or self.owner.actor._foot_cell(self.contact.position) != source
            or (source[1] - self.landing[1] != 1
                and not (_is_dry_ledge_drop(source, self.landing)
                         and self.owner.world.graph.edge(source, self.landing, allow_ordinary=False) is True))
            or sum(abs(a - b) for a, b in zip(source[::2], self.landing[::2])) != 1
        ):
            return "landing_unconfirmed"
        if self.contact is not None and not self.contact_drop:
            start = self.owner.actor._foot_cell(self.contact.position)
            rise = (
                launch in ("contact_rise", "supported_rise")
                and self.landing[1] - start[1] == 1
                and max(abs(self.landing[0] - start[0]), abs(self.landing[2] - start[2])) == 1
            )
            if self.edge.kind != "jump" or not (self.owner.actor._adjacent_contact_jump(start, self.landing) or rise):
                return "landing_unconfirmed"
        self.generation = self.owner.reports.pose_generation
        self.from_descent = (
            self.edge.kind == "drop"
            and self.owner.reports.observed_ground is False
            and self.owner.actor._descent_has_footing(self.owner.world.blocks, self.owner.actor._foot_cell(self.owner.actor.input_position)[1])
        )
        self.landing_pose = self.owner.actor._ordinary_prediction_pose() if self.from_descent else None
        self.landing_report = self.owner.reports.server_grounding if self.from_descent else None
        self.landing_terrain = self.owner.world.blocks.terrain_proof() if self.from_descent else None
        self.aligning = self.axial_source is not None and self.edge.kind == "walk"
        if self.contact_hop or self.axial_source is not None:
            actor = self.owner.actor
            self.launch_pose = actor._dry_prediction_pose(actor._ordinary_prediction_pose())
        self.drop_pose = self.owner.actor._unreported_ground_pose(self.owner.world.blocks) if self.launch == "supported_drop" else None
        if self.launch == "supported_drop" and (self.edge.kind != "drop" or self.departure is None or self.drop_pose is None):
            return "edge_unavailable"
        # Ordinary one-cell drops can stop on a narrow shelf without the
        # level runout required by an axial descent. Keep the actual source
        # for momentum transfer without changing the edge's coast geometry.
        source = self.owner.cursor.anchor
        self.step_down = (edge.kind == "drop" and source[1] == landing[1] + 1
                          and abs(source[0] - landing[0]) + abs(source[2] - landing[2]) == 1
                          and not edge.allow_ice)
        self.gap = edge.kind == "jump" and _is_gap_jump(source, landing)
        self.diagonal_rise = _is_diagonal_rise(source, landing)
        self.step_up = (edge.kind == "jump" and landing[1] == source[1] + 1
                        and max(abs(source[0] - landing[0]), abs(source[2] - landing[2])) == 1
                        and not edge.allow_ice and self.launch in ("ordinary", "contact_rise", "supported_rise"))
        self.dry_rise = self.step_up and snow_reads is None and launch in ("contact_rise", "supported_rise")
        self.witnessed = (self.step_down or self.gap or self.edge.allow_ice or self.contact is not None or self.from_descent or self.axial_source is not None
                          or self.contact_hop or self.launch == "supported_drop" or self.owner.goal_spec.pickup_descent)
        self.ground_hit = None
        self.predicted = None
        self.submitted_position = None
        self.correction = self.owner.reports.last_correction_tick
        self.observed_sequence = self.owner.actor._positions.sequence
        self.indeterminate = self.completed = self.uncertain_jump = False
        self.last_wire = None
        self.launch_sequence = self.owner.actor._positions.sequence
        self.jump_tick = None
        self.fall_tick = None
        self.corrected_release = None
        end = self.edge.frames[-1][1]
        self.floor = min(self.owner.actor.input_position[1] - 1.62, end.feet_position[1])
        # A new landing material can invalidate the reserved braking time
        # before the next frame even touches the lower bank.
        self.ice_landing = self.axial_source is not None and _ordinary_ground_profile(end) == "ice"
        # Keep the takeoff and landing floors in bounds when refreshing at the apex.
        self.water_gap = self.edge.frames[0][1]._terrain.water_gap
        self.terrain_origin = self.edge.frames[0][1]._terrain.origin
        reserved = self.edge.stop_frames + 2
        if not self.owner.budget.fits(reserved):
            return self.owner.outcome("budget")

        return await self.drive()

    @property
    def neutral_sent(self):
        return self.last_wire is not None and not self.last_wire[1]

    def release_proven(self):
        """Cancellation may arrive during pacing after the last neutral committed."""
        receipt, moving = self.last_wire
        if moving:
            return False
        actor = self.owner.actor
        if actor.ground_released_since(receipt.tick):
            return True
        return (receipt.confirmed and self.predicted is not None and self.predicted.on_ground
                and self.predicted.velocity == self.owner.motion.velocity == (0., 0., 0.)
                and actor.input_position is self.submitted_position and not self.observed_since_prediction()
                and self.matches(self.predicted, self.current_pose()))

    def pose_current(self):
        return (
            self.generation == self.owner.reports.pose_generation
            and self.owner.actor.input_position is not None
            and self.owner.reports.teleport_pending is None
            and can_release_input(self.owner)
        )

    def observed_since_prediction(self):
        return self.owner.reports.last_correction_tick != self.correction or self.owner.actor._positions.sequence != self.observed_sequence

    def prediction_pose_current(self):
        # The launch contact is no longer underfoot in the air. Its pose still owns the prediction.
        if self.contact_hop or self.axial_source is not None:
            actor = self.owner.actor
            if (self.launch_pose is None
                    or actor._dry_prediction_pose(actor._ordinary_prediction_pose()) != self.launch_pose
                    or actor._positions.sequence == self.owner.reports.external_motion_position_sequence):
                return False
        if self.corrected_release is not None:
            coast = self.corrected_release
            return (
                self.owner.reports.server_grounding is coast.grounding
                and self.owner.actor.position_observation is coast.observation
                and self.owner.reports.observed_ground is coast.grounding[1]
                and self.owner.actor._positions.sequence == coast.observation.sequence
                and self.owner.actor._positions.sequence != self.owner.reports.external_motion_position_sequence
                and self.owner.motion.unconfirmed_ground_release_tick is None
                and self.owner.actor._dry_prediction_pose(self.owner.actor._ordinary_prediction_pose()) == coast.pose
                and coast.terrain.current
            )
        if self.contact_drop:
            return self.owner.actor._idle_motion.contact_current(self.contact)
        if self.launch == "supported_drop":
            return self.owner.actor._unreported_ground_pose(self.owner.world.blocks) == self.drop_pose
        if self.from_descent:
            return self.owner.actor._ordinary_prediction_pose() == self.landing_pose
        return self.contact is None or self.owner.actor._ordinary_prediction_pose() == self.contact.pose

    def current_pose(self):
        if (
            not self.pose_current()
            or not self.prediction_pose_current()
            or self.indeterminate
            or self.corrected_release is None and (self.launch == "supported_drop" or self.contact_drop)
            and self.predicted is not None
            and self.owner.actor.input_position is not self.submitted_position
            or self.corrected_release is not None
            and self.owner.actor.input_position is not self.corrected_release.position
        ):
            return None
        if self.predicted is None:
            start = (
                self.departure()
                if self.departure is not None
                else self.owner.actor._navigation_ordinary_start(self.owner.world.blocks, idle_contact=self.contact is not None)
            )
            if not isinstance(start, tuple):
                return None
            grounded = True
        else:
            grounded = self.owner.reports.observed_ground if self.observed_since_prediction() else self.predicted.on_ground
        if grounded is None:
            return None
        x, eye_y, z = self.owner.actor.input_position
        vx, vy, vz = self.owner.motion.velocity
        reads = self.corrected_release.terrain if self.corrected_release is not None else self.landing_terrain
        with self.owner.world.blocks._track_navigation_terrain(reads) if reads is not None else nullcontext():
            return _capture_pose(
                self.owner.world.blocks,
                (x, eye_y - 1.62, z),
                (0.6, 1.8),
                self.owner.actor._rotation[1],
                ordinary=True,
                on_ground=grounded,
                terrain_origin=self.terrain_origin, allow_ice=self.edge.allow_ice, water_gap=self.water_gap,
                velocity=(vx, 0.0 if grounded else vy, vz),
            )

    @staticmethod
    def matches(expected, actual):
        return (
            isinstance(actual, PlayerSimulationState)
            and actual.on_ground == expected.on_ground
            and (not expected.on_ground or (
                (surface := _ordinary_ground_profile(expected)) is not None
                and _ordinary_ground_profile(actual) == surface
            ))
            and math.dist(actual.feet_position, expected.feet_position) <= _POSE_TOLERANCE
            and math.dist(actual.velocity, expected.velocity) <= _POSE_TOLERANCE
        )

    def coast_from(self, state):
        return (
            _ordinary_coast(state, self.floor)
            if self.axial_source is None
            else _axial_drop_coast(state, self.axial_source, self.landing, upper_only=self.aligning,
                                   compact=self.edge.compact_drop)
        )

    def approach_current(self, control):
        if self.diagonal_rise and control.jump:
            return self.owner.world.blocks.terrain.diagonal_rise_clearance(self.owner.cursor.anchor, self.landing) is True
        if self.gap_runup and self.jump_tick is None:
            return self.owner.world.graph.gap_open(self.owner.cursor.anchor, self.landing) is True
        if self.edge.compact_drop:
            return self.owner.world.blocks.terrain.dry_ledge_drop(self.axial_source, (self.landing,)) is True
        return (
            self.axial_source is None
            or not (control.forward or control.strafe)
            or (
                (self.aligning or self.owner.world.blocks.terrain.ice_stance(self.landing) == self.ice_landing)
                and self.owner.world.blocks.terrain.descent_landing(_runout(self.axial_source, self.landing), runout=True) is True
                and self.owner.world.graph.edge(self.axial_source, self.landing, allow_ordinary=False, check_descent_source=False)
                is True
            )
        )

    def record_axial_contact(self, current):
        if (
            self.ground_hit is None
            or not self.neutral_sent
            or not isinstance(current, PlayerSimulationState)
            or not current.on_ground
            or current.velocity != (0.0, 0.0, 0.0)
            or self.owner.actor.input_position is not self.submitted_position
            or not self.prediction_pose_current()
        ):
            return
        tick, report = self.ground_hit
        if report is None or report[1] or self.owner.reports.server_grounding is not report:
            return
        columns = {self.landing[::2]}
        if not self.edge.compact_drop:
            columns.add(_runout(self.axial_source, self.landing)[::2])
        target = (tick, self.landing[1], frozenset(columns))
        receipt = _PredictedDescent(
            target,
            self.axial_source[::2],
            self.owner.world.blocks,
            self.owner.world.dimension,
            self.owner.actor._ordinary_prediction_pose(),
            correction=report,
            position=self.submitted_position,
        )
        self.owner.actor.accept_local_descent(receipt)

    def supported_takeoff_current(self):
        if self.predicted is None:
            return self.departure is not None and self.departure() is not None
        # Only a level gap may carry a run-up into takeoff. The approach
        # belongs to this crossing and its grounded position is unchanged.
        return (self.gap_runup and self.predicted.on_ground
                and self.owner.actor.input_position is self.submitted_position
                and self.owner.actor._positions.sequence == self.launch_sequence
                and not self.observed_since_prediction() and self.prediction_pose_current())

    def proves_contact_hop(self, start, frames):
        if not isinstance(start, PlayerSimulationState) or not start.on_ground:
            return False
        if self.contact is not None:
            if not self.owner.actor._idle_motion.contact_current(self.contact) or self.owner.actor.input_position is not (
                self.contact.position if self.predicted is None else self.submitted_position
            ):
                return False
        elif self.supported_hop:
            if not self.supported_takeoff_current():
                return False
        elif (
            not self.contact_hop
            or not self.prediction_pose_current()
            or self.owner.reports.observed_ground is not True
            or (self.predicted is not None and self.owner.actor.input_position is not self.submitted_position)
        ):
            return False
        for controls, expected in frames:
            start = _simulate_dry_step(start, controls)
            if not self.matches(expected, start):
                return False
        return (
            start.on_ground
            and max(map(abs, start.velocity)) < _REST_SPEED
            and self.owner.world.blocks.terrain.level_walk_clearance(start.feet_position, start.feet_position) is True
        )

    def recheck_ordinary_frame(self, before, control, expected):
        current = _capture_pose(
            self.owner.world.blocks,
            before.feet_position,
            (0.6, 1.8),
            before.yaw,
            ordinary=True,
            on_ground=before.on_ground,
            velocity=before.velocity,
            terrain_origin=self.terrain_origin, allow_ice=self.edge.allow_ice, water_gap=self.water_gap,
        )
        if not self.matches(before, current):
            return False
        step = _simulate_dry_step(current, control)
        return self.matches(expected, step) and isinstance(self.coast_from(step), tuple)

    def motion_allowed(self, *, neutral_release):
        actor = self.owner.actor
        if actor._standard_ground_motion(self.owner.world.blocks):
            return True
        # A late vanilla speed change affects acceleration, not a simulated
        # zero-input coast. A gap run-up can need that stop before takeoff.
        boost = actor._observed_sprint_speed_at
        return (neutral_release and self.witnessed and (self.jump_tick is not None or self.step_down or self.gap)
                and boost is not None and boost[1] == self.generation
                and self.owner.surfaces.neutral_sprint_motion()
                and self.last_wire is not None and self.last_wire[0].confirmed
                and self.owner.motion.unconfirmed_ground_release_tick is None
                and not self.observed_since_prediction()
                and actor.input_position is self.submitted_position
                and self.predicted is not None and self.owner.motion.velocity == self.predicted.velocity)

    async def submit(self, control, state, *, releasing=False, before=None, launch_frames=()):
        if control.yaw is not None:
            self.owner.actor._set_facing(0.0, control.yaw)
        tick = self.owner.actor._tick
        self.correction = self.owner.reports.last_correction_tick
        self.observed_sequence = self.owner.actor._positions.sequence
        send = self.owner.release_frame if releasing else self.owner.send_input
        receipt = self.receipt = InputReceipt()
        revision = self.owner.world.blocks._navigation_revision
        origin, motion = self.owner.actor.input_position, self.owner.motion.velocity

        def mark_ordinary_submission(tick):
            nonlocal revision
            if (
                not self.pose_current()
                or not self.prediction_pose_current()
                or self.observed_since_prediction()
                or not self.motion_allowed(neutral_release=releasing and not moving)
                or self.snow_reads is not None and moving and not self.snow_reads.current
                or (self.supported_hop or self.snow_reads is not None)
                and (self.owner.actor.input_position is not origin or self.owner.motion.velocity != motion)
                or self.corrected_release is not None
                and (
                    not releasing
                    or control.jump
                    or control.forward
                    or control.strafe
                    or self.owner.actor.input_position is not origin
                    or self.owner.motion.velocity != motion
                    or origin is not self.corrected_release.position
                )
                or self.corrected_release is None and (self.launch == "supported_drop" or self.contact_drop)
                and (
                    (self.owner.actor._stop_requested or self.owner.expired())
                    and not releasing
                    or (
                        self.departure() is None
                        if self.predicted is None
                        else self.owner.actor.input_position is not self.submitted_position
                    )
                )
                or self.axial_source is not None
                and (control.forward or control.strafe)
                and (self.owner.actor._stop_requested or self.owner.expired())
                or launch_frames
                and (
                    self.owner.actor._stop_requested
                    or self.owner.expired()
                    or self.contact is not None
                    and not self.owner.actor._idle_motion.contact_current(self.contact)
                    or self.contact is None
                    and not self.supported_hop
                    and self.owner.reports.observed_ground is not True
                    or self.supported_hop
                    and (not (control.jump or self.gap_runup) or not self.supported_takeoff_current())
                )
            ):
                raise _StraightWalkUnsafe
            if revision != self.owner.world.blocks._navigation_revision:
                if (
                    not self.approach_current(control)
                    or not self.recheck_ordinary_frame(before, control, state)
                    or launch_frames
                    and not self.proves_contact_hop(self.current_pose(), launch_frames)
                ):
                    raise _StraightWalkUnsafe
                revision = self.owner.world.blocks._navigation_revision

        moving = bool(control.forward or control.strafe or control.jump)
        try:
            await send(FrameIntent(
                steering=Steering(move_vector=(control.strafe, control.forward)),
                jump=JumpIntent(jump_pressed=control.jump), override=MotionOverride(ordinary_step=state),
                hooks=SubmissionChecks(on_transport_send=mark_ordinary_submission if self.witnessed else None),
            ), count_motion=moving, receipt=receipt)
        except _StraightWalkUnsafe:
            if not self.witnessed or receipt.tick is not None:
                raise
            return False
        except (Exception, asyncio.CancelledError):
            self.indeterminate = receipt.tick is not None
            self.uncertain_jump = self.indeterminate and control.jump
            raise
        finally:
            transport_tick = receipt.tick
            if transport_tick is not None:
                self.last_wire = receipt, moving
                self.owner.travel.use_ground_velocity = True
                # All releases from this transition belong to this action.
                self.owner.transfer_release()
        if not self.prediction_pose_current() or (
            self.witnessed
            and revision != self.owner.world.blocks._navigation_revision
            and not self.observed_since_prediction()
            and not self.recheck_ordinary_frame(before, control, state)
        ):
            self.indeterminate = True
            self.uncertain_jump = control.jump
            return False
        if ((self.supported_hop or self.launch == "supported_drop") and self.ground_hit is not None
                and before.on_ground and state.on_ground and not moving and receipt.confirmed
                and not self.observed_since_prediction()):
            pose = self.owner.actor._unreported_ground_pose(self.owner.world.blocks)
            self.owner.travel.dry_paced_step = self.owner.cursor.plan, pose, origin, self.owner.actor.input_position
        self.predicted = state
        self.submitted_position = self.owner.actor.input_position
        if control.jump:
            self.jump_tick = transport_tick
        # Ordinary diagonal drops can leave a side support during braking.
        # Only the submitted, airborne part of that coast can be corrected.
        if (self.edge.kind == "drop" and not self.witnessed and not moving
                and not state.on_ground and self.fall_tick is None and receipt.confirmed):
            self.fall_tick = transport_tick
        if self.corrected_release is not None:
            if (
                transport_tick is None
                or self.observed_since_prediction()
                or self.owner.actor.input_position
                != (state.feet_position[0], state.feet_position[1] + 1.62, state.feet_position[2])
                or self.owner.motion.velocity != state.velocity
            ):
                self.indeterminate = True
                return False
            self.corrected_release.advance(before, state, self.owner.actor.input_position, receipt)
        if (
            (self.from_descent or self.axial_source is not None or self.step_down or self.gap_runup or self.launch == "supported_rise")
            and transport_tick is not None
            and not self.observed_since_prediction()
            and _landed(before, state)
        ):
            self.ground_hit = tick, self.owner.reports.server_grounding
        return True

    async def paced_submit(self, control, state, **options):
        slot = self.owner.travel.pacing.slot()
        accepted = await self.submit(control,state,**options)
        if self.receipt.confirmed:
            landing = self.landing if accepted and not options.get("releasing") else None
            await self.owner.finish_supported_frame(slot, self.receipt, landing=landing)
        return accepted

    def remember_corrected_contact(self, current):
        coast = self.corrected_release
        if (
            coast is None or coast.neutral is None
            or not isinstance(current, PlayerSimulationState)
            or not current.on_ground
            or current.velocity != (0.0, 0.0, 0.0)
            or self.owner.motion.velocity != current.velocity
            or self.owner.actor.input_position is not coast.position
            or self.owner.interrupted() is not None
            or not self.prediction_pose_current()
        ):
            return
        x, y, z = current.feet_position
        cell = self.owner.actor._foot_cell(coast.position)
        if self.fall_tick is not None:
            if cell != self.landing:
                return
            cells = (cell,)
        elif self.dry_rise:
            # The center can still be over the lower column. The intended
            # upper block must actually bear the stopped footprint.
            if self.landing not in _walking_footprint(cell[1], x, z):
                return
            cells = (self.landing,)
        else:
            cells = _walking_footprint(cell[1], x, z)
        reads = coast.terrain
        with self.owner.world.blocks._track_navigation_terrain(reads):
            # A corrected hop can coast onto a narrow edge rather than
            # its target. Only keep this local contact when a real dry
            # supporting column has a proved ordinary centering path.
            if self.owner.world.blocks.terrain.level_walk_clearance(
                current.feet_position, current.feet_position
            ) is not True or not any(
                self.owner.world.blocks.terrain.cruise_stance(cell)
                and isinstance(self.owner.actor._navigation_entry_path(self.owner.world.blocks, coast.position, cell), tuple)
                for cell in cells
            ):
                return
        if self.prediction_pose_current():
            self.owner.actor._idle_motion.commit_landing_contact(
                self.owner.world.blocks, coast.position, self.owner.actor._ordinary_prediction_pose(),
                grounding=coast.grounding, terrain=reads, generation=self.generation, navigation_only=self.dry_rise,
            )

    async def settle(self):
        report = self.owner.reports.server_grounding
        observation = self.owner.actor.position_observation
        pose = self.owner.actor._dry_prediction_pose(self.owner.actor._ordinary_prediction_pose())
        # A grounded correction supersedes the unreported launch pose. Only
        # the last confirmed directional input can own that new release.
        corrected_drop = (
            self.launch == "supported_drop" and self.result == "edge_unavailable"
            and self.last_wire is not None and self.last_wire[1] and self.last_wire[0].confirmed
            and report is not None and report[1] is True
            and report[0] == self.last_wire[0].tick == self.owner.reports.ground_correction_tick
        )
        # A stationary hop can be corrected onto the lip of a step.
        # Only an airborne report from this jump can anchor the
        # landing and neutral frames. A level gap has its own run-up proof.
        corrected_jump = (
            self.result == "position_changed" and self.edge.kind == "jump"
            and self.jump_tick is not None and report is not None and not report[1]
            and report[0] >= self.jump_tick
            and (not self.witnessed or self.launch == "supported_hop" and not self.gap_runup
                 or self.dry_rise)
        )
        corrected_fall = (
            self.result == "position_changed" and self.fall_tick is not None
            and self.neutral_sent and self.last_wire[0].confirmed
            and report is not None and not report[1] and report[3][1] < 0
            and self.fall_tick <= report[0] <= self.last_wire[0].tick
            and self.owner.actor._foot_cell(report[2])[::2] == self.landing[::2]
        )
        if (
            (corrected_drop or corrected_jump or corrected_fall)
            and self.owner.goal_spec.follow_wake is None
            and self.owner.goal_spec.pickup is None
            and self.owner.unassisted_route
            and not (self.owner.leases.opened_passages or self.owner.leases.pressure_passages)
            and self.owner.reports.observed_ground is report[1]
            and observation is not None
            and observation.source == "CorrectPlayerMovePrediction"
            and observation.sequence == self.owner.actor._positions.sequence > self.launch_sequence
            and self.owner.actor._positions.sequence != self.owner.reports.external_motion_position_sequence
            and report[2] is self.owner.actor.position is self.owner.actor.input_position
            and report[3] == self.owner.motion.velocity
            and pose is not None
            and self.owner.motion.unconfirmed_ground_release_tick is None
            and self.owner.interrupted() is None
        ):
            # Re-prove only a neutral stop. Never resume the discarded edge.
            if corrected_drop:
                self.floor = self.owner.actor._foot_cell(report[2])[1]
            self.corrected_release = _CorrectedCoast(
                report, observation, pose, self.owner.world.blocks.terrain_proof(),
                self.owner.actor.input_position,
            )
            self.witnessed = True
        if await self.owner.drive_supported_ground(self, releasing=True):
            return True
        if self.pose_current():
            self.owner.actor.defer_ground_release()
            # The reserved frame could have delivered a raw jump press.
            if self.uncertain_jump:
                self.owner.actor.owe_jump_release()
            await self.owner.release_frame(FrameIntent(override=MotionOverride(hold_position=True)))
        return False

    async def coast_step(self):
        if not (self.owner.budget.remaining > 1 and self.pose_current()
                and self.motion_allowed(neutral_release=True)):
            return False
        current = self.current_pose()
        if not isinstance(current,PlayerSimulationState):
            return False
        coast = self.coast_from(current)
        if not isinstance(coast,tuple):
            return False
        if coast:
            controls, frame = coast[0]
            return RECHECK if await self.paced_submit(controls,frame,releasing=True,before=current) else False
        if not self.neutral_sent or (self.corrected_release is not None and self.corrected_release.needs_neutral):
            if self.launch in ("supported_drop", "supported_hop") or self.contact_drop or self.corrected_release is not None:
                if not await self.submit(PlayerSimulationControls(),current,releasing=True,before=current):
                    return False
            else:
                await self.owner.release_frame(FrameIntent(override=MotionOverride(ordinary_step=current)))
                if not self.prediction_pose_current():
                    return False
        settled = self.current_pose()
        self.remember_corrected_contact(settled)
        if (self.contact_drop and self.neutral_sent and isinstance(settled,PlayerSimulationState)
                and settled.on_ground and settled.velocity == self.owner.motion.velocity == (0.,0.,0.)):
            self.owner.actor._idle_motion.transfer_contact(self.contact,self.owner.actor.input_position)
        return True

    async def step(self):
        next_frame = next(self.frames, None)
        if next_frame is None:
            return self.complete()
        index, (controls, expected) = next_frame
        if self.gap_runup and (not index or controls.jump) and self.owner.callbacks.guard is not None:
            if not self.owner.callbacks.guard.check():
                return self.owner.outcome("stopped")
        if not self.owner.actor._standard_ground_motion(self.owner.world.blocks):
            return "edge_unavailable"
        current = self.current_pose()
        if not isinstance(current,PlayerSimulationState):
            return "edge_unavailable"
        if self.predicted is not None and not self.matches(self.predicted,current):
            return "position_changed"
        # End only the neutral braking tail. The same navigation owner
        # remains responsible for stopping if the next walk is interrupted.
        drop = self.step_down and self.ground_hit is not None
        supported = self.owner.reports.observed_ground is None
        if supported:
            carry = (self.launch == "supported_rise" and self.ground_hit is not None
                     or self.launch == "supported_drop" and drop)
        else:
            carry = self.launch == "contact_rise" or self.launch == "ordinary" and drop
        if self.gap_runup:
            carry = self.jump_tick is not None and self.ground_hit is not None
        if (carry and not self.diagonal_rise and self.snow_reads is None and self.contact is None and self.neutral_sent
                and self.owner.actor._positions.sequence == self.launch_sequence
                and current.on_ground and self.owner.actor.input_position is self.submitted_position
                and not self.observed_since_prediction() and rolling_departure(self.owner, self.landing)
                and isinstance(self.coast_from(current), tuple)):
            sweep = (GroundSweep("cruise", self.owner.surfaces.check_cruise_coast) if supported else
                     GroundSweep("planning", self.owner.surfaces.check_dry_planning_coast))
            self.owner.retain_release(ReleaseGeometry(sweep=sweep, direct=True))
            self.owner.travel.land(self.landing[1])
            self.completed = True
            return ROLLING_LANDING
        # BDS can interpret a second forward press as sprint during a
        # walk-speed takeoff. Strafe along the same world vector and check
        # the actual input against both the planned step and its coast.
        if (controls.forward and (self.gap or self.step_down or self.step_up and not controls.strafe)
                and self.owner.cursor.movement_only
                and not (self.owner.leases.opened_passages or self.owner.leases.pressure_passages)):
            controls = replace(controls, strafe=controls.forward, forward=0., yaw=_wrap_yaw(controls.yaw + 90.))
        step = _simulate_dry_step(current,controls)
        if (not self.approach_current(controls) or not self.matches(expected,step)
                or not isinstance(self.coast_from(step),tuple)):
            return "edge_unavailable"
        launch_frames = ()
        if (self.contact is not None or self.contact_hop) and (self.predicted is None or controls.jump):
            launch_frames = self.edge.frames[index:]
            if not self.proves_contact_hop(current,launch_frames):
                return "edge_unavailable"
        if not await self.paced_submit(controls,step,before=current,launch_frames=launch_frames):
            return "edge_unavailable"
        return RECHECK

    def complete(self):
        current = self.current_pose()
        if not self.matches(self.predicted,current) or not (
            self.contact is None and not self.contact_hop or (
                current.on_ground and max(map(abs,current.velocity)) < _REST_SPEED
                and self.owner.world.blocks.terrain.level_walk_clearance(current.feet_position,current.feet_position) is True
            )
        ):
            return "position_changed"
        self.owner.travel.accepted_level = self.axial_source[1] if self.aligning else self.landing[1]
        self.completed = True
        if self.contact is not None and self.owner.actor.input_position is self.submitted_position:
            self.owner.actor._idle_motion.transfer_contact(self.contact,self.submitted_position)
        elif self.from_descent and (stop := self.owner.interrupted()) is not None:
            self.completed = False
            return stop
        elif (self.from_descent and self.ground_hit is not None and current.on_ground and self.neutral_sent
                and current.velocity == (0.,0.,0.) and self.owner.reports.server_grounding is self.landing_report
                and self.landing_terrain.current):
            self.owner.actor._idle_motion.commit_landing_contact(
                self.owner.world.blocks,self.submitted_position,self.landing_pose,
                grounding=self.landing_report,terrain=self.landing_terrain,generation=self.generation,full_footprint=True,
            )
        return None

    async def drive(self):
        self.result = "edge_unavailable"
        settled = True
        unwinding = False
        self.frames = iter(enumerate(self.edge.frames))
        try:
            result = await self.owner.drive_supported_ground(self)
            if result is not None:
                self.result = result
        except (Exception, asyncio.CancelledError):
            unwinding = True
            raise
        finally:
            if not self.completed and self.last_wire is not None and not self.contact_drop and self.owner.actor._idle_motion.contact is self.contact:
                self.owner.actor._idle_motion.discard_contact()
            if self.last_wire is not None and not self.completed:
                try:
                    settled = await self.settle()
                except (Exception, asyncio.CancelledError):
                    # submit() transferred release ownership to this crossing.
                    # The coast can be interrupted before its next wire entry.
                    if self.pose_current() and not self.release_proven():
                        self.owner.actor.defer_ground_release()
                    if not unwinding:
                        raise
                finally:
                    if self.contact_drop and self.owner.actor._idle_motion.contact is self.contact:
                        self.owner.actor._idle_motion.discard_contact()
        if self.completed:
            if self.result is ROLLING_LANDING:
                return self.result
            if self.axial_source is not None and self.owner.interrupted() is None:
                self.record_axial_contact(self.current_pose())
            return None
        if self.last_wire is not None and not settled:
            if isinstance(self.result, NavigationResult):
                return _input_release_outcome(self.result, unconfirmed=True)
            self.owner.invalidate("input_release_unconfirmed")
            return _input_release_outcome(
                self.owner.outcome("unknown", reason="input_release_unconfirmed"), unconfirmed=True
            )
        if self.last_wire is not None and self.pose_current():
            if self.axial_source is not None and self.owner.interrupted() is None:
                self.record_axial_contact(self.current_pose())
            self.owner.travel.accepted_level = self.owner.actor._foot_cell(self.owner.actor.input_position)[1]
        return self.result
