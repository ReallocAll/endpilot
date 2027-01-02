"""Terrain- and observation-bound idle gravity, separate from input submission."""

import math
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from ._movement_position import PositionObservation
from ._route_motion import (
    _IdleFallRelease,
    _PlayerCorrection,
    _walking_footprint,
)
from .navigation import Cell, Point
from .stair_motion import Surface
from .simulation import (
    _CAPTURE_HEIGHT,
    _GROUND_FRICTION,
    _JUMP_GRAVITY,
    _JUMP_VERTICAL_DRAG,
    _PLAYER_HALF_WIDTH,
    _POSE_TOLERANCE,
    _REST_SPEED,
    PlayerSimulationControls,
    PlayerSimulationState,
    _capture_pose,
    _capture_terrain,
    _collision_pose,
    _jump_step,
    _ordinary_coast,
    _simulate_dry_step,
)

if TYPE_CHECKING:
    from .blocks import Blocks
    from ._terrain_proof import TerrainProof
    from .movement import Movement


@dataclass(frozen=True,slots=True)
class UnreportedGroundContact:
    """A route-local reference to one unchanged unreported input pose."""
    blocks: "Blocks"
    stamp: tuple
    position: Point


@dataclass(frozen=True, slots=True)
class IdleFallContact:
    blocks: "Blocks"
    dimension: int
    pose: tuple
    sequence: int
    grounding: _PlayerCorrection
    position: Point
    terrain: "TerrainProof | None" = None
    owner_epoch: tuple[int, int] | None = None
    navigation_only: bool = False


@dataclass(frozen=True, slots=True)
class _UnreportedPose:
    """Local prediction bound to an accepted observation and dry terrain."""

    blocks: "Blocks"
    observation: PositionObservation
    epoch: int
    pose: tuple
    prediction_pose: tuple
    terrain: "TerrainProof"
    position: Point


@dataclass(frozen=True, slots=True)
class RespawnIdleFall(_UnreportedPose):
    """A short dry gravity sequence anchored to an actual unreported Respawn."""

    velocity: Point
    frames: tuple[PlayerSimulationState, ...]
    path: bool


@dataclass(frozen=True, slots=True)
class IdleFallFrame:
    """Proof inputs captured before sending a neutral gravity frame."""

    blocks: "Blocks"
    dimension: int
    revision: int
    pose: tuple
    sequence: int
    grounding: _PlayerCorrection
    origin: Point
    velocity: Point
    correction_tick: int
    release: _IdleFallRelease | None


class IdleMotion:
    """Local support/release witnesses; reading them never updates server grounding."""

    def __init__(self, actor: "Movement") -> None:
        self._actor = actor
        self.contact: IdleFallContact | None = None
        self.release: _IdleFallRelease | None = None
        self.respawn: RespawnIdleFall | None = None
        self._path_landing: tuple[_UnreportedPose, int] | None = None
        self._respawn_rest: int | None = None
        self._coverage_requests: set[Cell] = set()
        self._last_coverage_request_tick: int | None = None

    def unreported_reference(self,blocks,stamp,position):
        actor=self._actor
        if stamp is None or stamp!=actor._unreported_ground_pose(blocks) or actor.input_position is not position:
            return None
        return UnreportedGroundContact(blocks,stamp,position)

    def released_origin_current(self, blocks):
        return self._path_landing_current(self._path_landing, blocks, self._actor._unreported_ground_pose(blocks))

    def unreported_standing(self,blocks,reference):
        actor=self._actor
        stamp=actor._unreported_ground_pose(blocks)
        return stamp is not None and ((reference is not None and reference.blocks is blocks
                and reference.stamp==stamp and reference.position is actor.input_position)
                or actor._settled_unreported_ground_origin()
                or self._path_landing_current(self._path_landing, blocks, stamp))

    def unreported_surface_current(self,reference,*,traversal=False):
        if self.unreported_reference(reference.blocks,reference.stamp,reference.position) is None:return False
        x,y,z=reference.position
        feet=(x,y-1.62,z)
        if traversal:
            footing=Surface.TRAVERSAL.footing(reference.blocks,feet)
            return footing is not None and footing is not False
        return reference.blocks.terrain.level_walk_clearance(feet,feet) is True

    def clear_on_observation(self) -> None:
        self.contact = self.release = self.respawn = None
        self._path_landing = self._respawn_rest = None
        self._coverage_requests.clear()

    def rebase_observed_contact(self, contact, position, grounding):
        """Transfer a previously verified zero-delta contact onto an accepted report."""
        self.contact = replace(
            contact, position=position, sequence=self._actor._positions.sequence, grounding=grounding,
        )

    def invalidate_pose(self):
        self.contact = self.release = None
        self._path_landing = self._respawn_rest = None

    def capture_frame(self, blocks, origin: Point, velocity: Point) -> IdleFallFrame:
        actor = self._actor
        return IdleFallFrame(
            blocks,
            blocks.dimension_id,
            blocks._navigation_revision,
            actor._ordinary_prediction_pose(),
            actor._positions.sequence,
            actor._reports.server_grounding,
            origin,
            velocity,
            actor._reports.last_correction_tick,
            self.release,
        )

    def same_observation(self, frame: IdleFallFrame) -> bool:
        actor = self._actor
        return (
            actor._positions.sequence == frame.sequence
            and actor._reports.server_grounding is frame.grounding
            and actor._reports.last_correction_tick == frame.correction_tick
        )

    def frame_current(self, frame: IdleFallFrame, *, strict_carry=False) -> bool:
        actor = self._actor
        return (
            self.fall_allowed(frame.blocks)
            and actor._positions.input_origin is frame.origin
            and frame.blocks.dimension_id == frame.dimension
            and actor._ordinary_prediction_pose() == frame.pose
            and self.same_observation(frame)
            and self.release is frame.release
            and (
                not strict_carry
                or actor._motion.velocity == frame.velocity
                and frame.blocks._navigation_revision == frame.revision
            )
        )

    def validate_result(
        self, frame: IdleFallFrame, step: PlayerSimulationState | None
    ) -> bool:
        if not self.frame_current(frame):
            return False
        if step is None or frame.blocks._navigation_revision == frame.revision:
            return True
        updated = self.step()
        return isinstance(updated, PlayerSimulationState) and (
            updated.feet_position,
            updated.velocity,
            updated.on_ground,
        ) == (step.feet_position, step.velocity, step.on_ground)

    def advance_respawn(
        self, attempt: RespawnIdleFall, position: Point, velocity: Point
    ) -> None:
        if self.respawn is attempt and self._actor._positions.input_origin is position:
            # Continue only from a local prediction that the transport actually submitted.
            submitted = replace(
                attempt, position=position, velocity=velocity, frames=attempt.frames[1:]
            )
            self.respawn = submitted if submitted.frames else None
            if not submitted.frames and submitted.path:
                # Equal neutral submissions replace the tuple, but only a
                # displacement advances the origin revision. Never rejoin
                # this contact after moving away and returning.
                self._path_landing = submitted, self._actor._positions.origin_revision

    def commit_frame(
        self,
        frame: IdleFallFrame,
        step: PlayerSimulationState,
        position: Point,
        velocity: Point,
        *,
        ordinary_carry: bool,
        fall_velocity: float,
    ) -> None:
        actor = self._actor
        if actor._positions.input_origin is not position:
            return
        blocks = frame.blocks
        ground = step.on_ground
        feet = step.feet_position
        settled = ground and velocity == (0.0, 0.0, 0.0)
        release = frame.release
        if ordinary_carry and release is None:
            if (
                ground
                and position[1] - frame.origin[1] > fall_velocity + 1e-9
                and blocks.terrain.level_walk_clearance(feet, feet) is True
            ):
                # A submitted collision is still local; check the next neutral frame.
                self.release = _IdleFallRelease(
                    position,
                    velocity,
                    frame.pose,
                    frame.grounding,
                    feet[1],
                    frozenset(
                        cell[::2]
                        for cell in _walking_footprint(
                            actor._foot_cell(position)[1], position[0], position[2]
                        )
                    ),
                    None,
                    True,
                    frame.revision,
                )
            return
        if release is not None:
            self.release = (
                None
                if settled
                else replace(
                    release, position=position, velocity=velocity, grounded=ground
                )
            )
        if (
            settled
            and (
                release is not None
                or position[1] - frame.origin[1] > fall_velocity + 1e-9
            )
            and blocks.terrain.level_walk_clearance(feet, feet) is True
        ):
            if ordinary_carry:
                self.remember_contact(blocks, position, frame.pose, full_footprint=True)
            else:
                self.contact = IdleFallContact(
                    blocks,
                    frame.dimension,
                    frame.pose,
                    frame.sequence,
                    frame.grounding,
                    position,
                    owner_epoch=(actor._dimension_epoch, actor._reports.pose_generation),
                )

    def commit_coast(
        self,
        contact: IdleFallContact,
        *,
        origin: Point,
        position: Point,
        velocity: Point,
        idle_fall: bool,
        idle_coast: bool,
        coast_terrain,
        stationary_commit: bool = False,
    ) -> None:
        actor = self._actor
        # The input owner actually committed a neutral frame at this exact
        # prior anchor. Its observed support must still be current after send.
        stationary_transfer = (
            stationary_commit and actor._active_done is None and actor._action_lock.locked()
            and position == origin and velocity == (0., 0., 0.)
            and coast_terrain is not None
            and coast_terrain.current
        )
        if (
            not (
                idle_fall or stationary_transfer or actor._active_done is None and contact.terrain is not None
            )
            or contact.position is not origin
            or self.contact is not contact
            or actor._positions.input_origin is not position
        ):
            return
        if (
            (position == origin and velocity == (0.0, 0.0, 0.0))
            or coast_terrain is not None
            and coast_terrain.current
        ):
            self.transfer_contact(contact, position)
        elif idle_coast:
            self.contact = None

    @staticmethod
    def jump_landing_proven(
        blocks, origin: Point, position: Point, motion: Point
    ) -> bool:
        # The legacy jump floor clamps Y even over missing terrain or empty space.
        # Re-run the submitted frame with unclamped descent and observed collision.
        feet = origin[0], origin[1] - 1.62, origin[2]
        start = _capture_pose(
            blocks,
            feet,
            (0.6, 1.8),
            0.0,
            ordinary=True,
            on_ground=False,
            velocity=motion,
        )
        if not isinstance(start, PlayerSimulationState):
            return False
        step = _simulate_dry_step(start, PlayerSimulationControls())
        end = position[0], position[1] - 1.62, position[2]
        return (
            isinstance(step, PlayerSimulationState)
            and step.on_ground
            and math.dist(step.feet_position, end) <= _POSE_TOLERANCE
        )

    def _respawn_origin(self, blocks):
        actor = self._actor
        observation = actor.position_observation
        if (
            blocks is None
            or observation is None
            or observation.source != "Respawn"
            or observation.position is not actor.position
            or observation.sequence != actor._positions.sequence
            or actor._reports.observed_ground is not None
            or actor._reports.server_grounding is not None
            or actor._active_done is not None
            or actor._input_source is not None
            or actor._move_target is not None
            or actor._held_controls
            or any(actor._manual_vector or ())
            or self.release is not None
            or actor._sprint_release_pending
            or actor._sneak_release_pending
            or actor._vehicles.controls_boat
            or actor._vehicles.controls_horse
            or actor._awaiting_dismount_pose
            or not actor._standard_ground_motion(blocks)
        ):
            return None
        return actor._unreported_ground_pose(blocks)

    def _dry_pose_current(self, attempt: _UnreportedPose) -> bool:
        actor = self._actor
        return (
            actor._predicted_jump_blocks is attempt.blocks
            and actor.position_observation is attempt.observation
            and actor._dimension_epoch == attempt.epoch
            and actor._dry_prediction_pose(actor._ordinary_prediction_pose())
            == attempt.prediction_pose
            and attempt.terrain.current
        )

    def _path_landing_current(self, landing, blocks, stamp) -> bool:
        if landing is None:
            return False
        attempt, revision = landing
        actor = self._actor
        return (
            actor._positions.origin_revision == revision
            and actor.input_position == attempt.position
            and attempt.blocks is blocks and attempt.pose == stamp
            and actor._motion.velocity == (0.0, 0.0, 0.0)
            and self._dry_pose_current(attempt)
        )

    def path_release(self, graph, reference):
        """Capture a stationary fractional contact before its neutral submission."""
        actor, blocks = self._actor, graph.blocks
        if (reference.blocks is not blocks or any(actor._motion.velocity)
                or self.unreported_reference(blocks, reference.stamp, reference.position) is None):
            return None
        cell = actor._foot_cell(reference.position)
        if actor._stopped_input_pose(blocks, owner="navigation") is None:
            return None
        reads = blocks.terrain_proof()
        with blocks._track_navigation_terrain(reads):
            if not actor._navigation_fractional_stop(graph, cell):
                return None
        pose = _UnreportedPose(blocks, actor.position_observation, actor._dimension_epoch, reference.stamp,
                               actor._dry_prediction_pose(actor._ordinary_prediction_pose()), reads, reference.position)
        return pose, actor._positions.origin_revision

    def accept_path_release(self, landing):
        blocks = landing[0].blocks
        if (self._path_landing_current(landing, blocks, self._actor._unreported_ground_pose(blocks))
                and self._actor._stopped_input_pose(blocks, owner="navigation") is not None):
            self._path_landing = landing

    def respawn_current(self, attempt: RespawnIdleFall) -> bool:
        actor = self._actor
        return (
            self.respawn is attempt
            and self._dry_pose_current(attempt)
            and self._respawn_origin(attempt.blocks) == attempt.pose
            and actor._positions.input_origin is attempt.position
            and actor._motion.velocity == attempt.velocity
        )

    def abandon_respawn(self, attempt: RespawnIdleFall, tick: int, *, uncertain=False):
        actor = self._actor
        if self.respawn is not attempt:
            return
        self.respawn = None
        if (
            actor.position_observation is attempt.observation
            and actor._dimension_epoch == attempt.epoch
            and (
                uncertain
                or attempt.position is not attempt.observation.position
                or attempt.velocity != (0.0, 0.0, 0.0)
            )
        ):
            actor.defer_ground_release(tick)

    async def prepare_respawn(self) -> RespawnIdleFall | None:
        actor = self._actor
        previous = self.respawn
        if previous is not None:
            if self.respawn_current(previous):
                return previous
            self.abandon_respawn(previous, actor._tick)
            return None
        blocks = actor._predicted_jump_blocks
        pose = self._respawn_origin(blocks)
        observation = actor.position_observation
        if observation is None or actor._motion.velocity != (0.0, 0.0, 0.0):
            return None
        # A neutral frame may precede the first terrain observation.
        original = actor._positions.input_origin is observation.position
        if original:
            self._respawn_rest = actor._positions.origin_revision
        if pose is None or self._respawn_rest != actor._positions.origin_revision:
            return None
        x, eye_y, z = actor._positions.input_origin
        feet = (x, eye_y - 1.62, z)
        level = round(feet[1])
        path = abs(feet[1] - level) <= _POSE_TOLERANCE
        if not path and not original:
            return None
        prediction_pose = actor._dry_prediction_pose(actor._ordinary_prediction_pose())
        if prediction_pose is None:
            return None
        reads = blocks.terrain_proof()
        with (
            blocks._track_navigation_terrain(reads),
            blocks._track_missing_sections() as missing,
        ):
            # Respawn can round the collision plane of a dry 15/16 path up.
            if path:
                for cell in _walking_footprint(level, x, z):
                    support = blocks.terrain.dry_grass_path_stance(cell)
                    if support is False:
                        self._respawn_rest = None
                    if support is not True:
                        return None
            terrain = _capture_terrain(blocks, feet, (0.6, 1.8), ordinary=True)
            normalized = _collision_pose(terrain, feet)
            if (
                normalized is not None
                and math.dist(normalized, feet) <= _POSE_TOLERANCE
            ):
                start = _capture_pose(
                    blocks,
                    normalized,
                    (0.6, 1.8),
                    actor._rotation[1],
                    ordinary=True,
                    on_ground=False,
                )
                if isinstance(start, PlayerSimulationState):
                    coast = _ordinary_coast(start, feet[1] - 1.0)
                    if isinstance(coast, tuple) and coast:
                        landing = coast[-1][1]
                        fx, fy, fz = landing.feet_position
                        if (
                            landing.on_ground
                            and landing.velocity == (0.0, 0.0, 0.0)
                            and _POSE_TOLERANCE < feet[1] - fy <= 1.0
                            and blocks.terrain.level_walk_clearance(
                                landing.feet_position, landing.feet_position
                            )
                            is True
                            and (
                                abs(fy - (level - 1 / 16)) <= _POSE_TOLERANCE
                                if path else all(
                                    blocks.terrain.cruise_stance(cell)
                                    for cell in _walking_footprint(
                                        math.floor(fy + _POSE_TOLERANCE), fx, fz
                                    )
                                )
                            )
                        ):
                            self.respawn = RespawnIdleFall(
                                blocks,
                                observation,
                                actor._dimension_epoch,
                                pose,
                                prediction_pose,
                                reads,
                                actor._positions.input_origin,
                                actor._motion.velocity,
                                tuple(frame for _, frame in coast),
                                path,
                            )
                            return self.respawn
        # The dry integrator can sweep at most one block down here.
        await self._request_local_coverage(blocks, feet, descent=1.0, missing=missing)
        return None

    async def request_corrected_fall_coverage(self) -> None:
        """Warm only announced missing sections for a current idle falling correction."""
        actor = self._actor
        blocks = actor._predicted_jump_blocks
        grounding = actor._reports.server_grounding
        observation = actor.position_observation
        if (
            self.release is not None
            or grounding is None
            or observation is None
            or actor._held_controls
            or actor._sprint_release_pending
            or actor._sneak_release_pending
            or observation.source != "CorrectPlayerMovePrediction"
            or grounding[0] != actor._reports.last_correction_tick
            or observation.position is not grounding[2]
            or actor.input_position is not grounding[2]
            or not self.fall_allowed(blocks, read_only=True)
        ):
            return
        vx, vy, vz = grounding[3]
        if (
            vx
            or vz
            or actor._motion.velocity != grounding[3]
            or not math.isfinite(vy)
            or vy >= 0
            or -vy
            > _JUMP_GRAVITY * _JUMP_VERTICAL_DRAG / (1 - _JUMP_VERTICAL_DRAG)
            + _POSE_TOLERANCE
        ):
            return
        x, eye_y, z = grounding[2]
        feet = x, eye_y - 1.62, z
        if not all(map(math.isfinite, feet)):
            return
        # Reuse the existing collision sweep. Do not infer a surface from
        # an announced or requested section: only an observed response can
        # establish terrain. The scheduler will resample on its next tick.
        with blocks._track_missing_sections() as missing:
            step = self.step()
        if step is False and missing:
            await self._request_local_coverage(
                blocks, feet, descent=-vy, missing=missing
            )

    async def _request_local_coverage(
        self, blocks, feet: Point, *, descent: float, missing: set[Cell]
    ) -> None:
        # At most one submitted request per idle tick, without waiting for a
        # response. Match the possible collision envelope, not an entire chunk.
        actor = self._actor
        if self._last_coverage_request_tick == actor._tick:
            return
        x, y, z = feet
        lower = tuple(
            math.floor(value) >> 4
            for value in (
                x - _PLAYER_HALF_WIDTH - _POSE_TOLERANCE,
                y - descent - 0.5 - _POSE_TOLERANCE,
                z - _PLAYER_HALF_WIDTH - _POSE_TOLERANCE,
            )
        )
        upper = tuple(
            math.floor(value) >> 4
            for value in (
                x + _PLAYER_HALF_WIDTH + _POSE_TOLERANCE,
                y + 1.8 + 0.0625,
                z + _PLAYER_HALF_WIDTH + _POSE_TOLERANCE,
            )
        )
        for section in sorted(missing):
            cx, sy, cz = section
            if (
                not all(
                    a <= v <= b for a, v, b in zip(lower, section, upper, strict=True)
                )
                or section in self._coverage_requests
                or blocks._section_observed(section)
                or len(self._coverage_requests) >= 8
            ):
                continue
            position = cx << 4, sy << 4, cz << 4
            state = blocks._requestable_column(position)
            if (
                state is None
                or not state.announced
                or sy in state.requested
                or sy in state.pending
            ):
                continue
            self._coverage_requests.add(section)
            self._last_coverage_request_tick = actor._tick
            state.pending.add(sy)
            epoch = actor._dimension_epoch
            try:
                await blocks.request_sub_chunk(position)
            except ConnectionError:
                if epoch == actor._dimension_epoch and not actor._changing_dimension:
                    raise
            finally:
                state.pending.discard(sy)
            return

    def fall_allowed(self, blocks, *, walking=False, read_only=False) -> bool:
        actor = self._actor
        grounding = actor._reports.server_grounding
        return not (
            blocks is None
            or actor._predicted_jump_blocks is not blocks
            or (not walking and actor._active_done is not None)
            or actor._reports.observed_ground is not False
            or actor._reports.teleport_pending is not None
            or actor._motion.unconfirmed_ground_release_tick is not None
            or actor._motion.pending_landing is not None
            or actor._motion.predicted_descent is not None
            or actor._motion.jump.floor is not None
            or actor._motion.jump_was_pressed
            or "jump" in actor._held_controls
            or actor._vehicles.controls_boat
            or actor._vehicles.controls_horse
            or actor._awaiting_dismount_pose
            or (actor._entities is not None and actor._entities.vehicle() is not None)
            or actor._positions.sequence == actor._reports.external_motion_position_sequence
            or grounding is None
            or grounding[1]
            or grounding[2] is not actor.position
            or (not walking and actor._motion.fall_velocity is None)
            or actor._ordinary_prediction_pose() is None
            or not actor._standard_ground_motion(blocks)
            or (
                (any(actor._manual_vector or ()) or actor._move_target is not None)
                if read_only
                else any(actor._manual_directions() or ())
            )
        )

    def contact_current(self, contact: IdleFallContact, *, read_only=False) -> bool:
        actor = self._actor
        return (
            self.contact is contact
            and contact.owner_epoch == (actor._dimension_epoch, actor._reports.pose_generation)
            and self.fall_allowed(contact.blocks, walking=True, read_only=read_only)
            and contact.blocks.dimension_id == contact.dimension
            and actor._ordinary_prediction_pose() == contact.pose
            and (
                contact.terrain is None
                or contact.terrain.current
            )
            and actor._positions.sequence == contact.sequence
            and actor._reports.server_grounding is contact.grounding
        )

    def contact_proven(self, contact: IdleFallContact) -> bool:
        actor = self._actor
        if contact.navigation_only or not self.contact_current(contact, read_only=True):
            return False
        position = actor._positions.input_origin
        if position is not contact.position:
            return False
        x, eye_y, z = contact.position
        feet = x, eye_y - 1.62, z
        # A state read must not seed a caller-owned navigation terrain token.
        with contact.blocks._track_navigation_terrain(None):
            return contact.blocks.terrain.level_walk_clearance(feet, feet) is True

    def settled_contact(self, blocks=None) -> bool:
        """Current locally settled vertical motion, not an observed ground bit."""
        contact = self.contact
        return (
            contact is not None
            and (blocks is None or contact.blocks is blocks)
            and self._actor._motion.velocity[1] == 0.0
            and self.contact_proven(contact)
        )

    def remember_contact(self, blocks, position, pose, *, full_footprint=False, navigation_only=False) -> IdleFallContact | None:
        actor = self._actor
        if (
            not self.fall_allowed(blocks, walking=True)
            or actor._positions.input_origin is not position
        ):
            return
        x, y, z = position
        feet = x, y - 1.62, z
        terrain = blocks.terrain_proof()
        with blocks._track_navigation_terrain(terrain):
            if blocks.terrain.level_walk_clearance(feet, feet) is not True:
                return
            if full_footprint and not all(
                blocks.terrain.cruise_stance(cell)
                for cell in _walking_footprint(actor._foot_cell(position)[1], x, z)
            ):
                return
        self.contact = IdleFallContact(
            blocks,
            blocks.dimension_id,
            pose,
            actor._positions.sequence,
            actor._reports.server_grounding,
            position,
            terrain,
            (actor._dimension_epoch, actor._reports.pose_generation),
            navigation_only=navigation_only,
        )
        return self.contact

    def commit_landing_contact(self, blocks, position, pose, *, grounding, terrain, generation,
                               full_footprint=False, navigation_only=False) -> bool:
        """Publish a settled, already-submitted local contact, not a goal receipt.

        The collision producer retains its actual terrain and correction proof
        through braking. The motion owner rechecks the live identity and support
        before replacing any local contact; no route status participates here.
        """
        actor = self._actor
        if (
            terrain is None or grounding is None
            or position is not actor._positions.input_origin
            or actor._reports.server_grounding is not grounding
            or actor._reports.pose_generation != generation
            or actor._ordinary_prediction_pose() != pose
            or actor._motion.velocity != (0., 0., 0.)
            or not terrain.current
        ):
            return False
        contact = self.remember_contact(blocks, position, pose, full_footprint=full_footprint,
                                        navigation_only=navigation_only)
        return contact is not None and self.contact_at(blocks) is contact

    def discard_contact(self, expected=None):
        if expected is None or self.contact is expected:
            self.contact = None

    def discard_release(self, expected=None):
        if expected is None or self.release is expected:
            self.release = None

    def retain_release(self, release):
        self.release = release

    def contact_at(self, blocks, level=None) -> IdleFallContact | None:
        actor = self._actor
        contact = self.contact
        if contact is None or contact.blocks is not blocks:
            return None
        if (
            self.contact_current(contact, read_only=True)
            and actor._positions.input_origin is contact.position
        ):
            x, eye, z = contact.position
            feet = x, eye - 1.62, z
            if blocks.terrain.level_walk_clearance(feet, feet) is True:
                if level is None or abs(feet[1] - level) <= _POSE_TOLERANCE:
                    return contact
                return None
        return None

    def transfer_contact(self, contact: IdleFallContact, position: Point) -> None:
        if self._actor._positions.input_origin is position and self.contact_current(contact):
            x, eye, z = position
            feet = x, eye - 1.62, z
            blocks, terrain = contact.blocks, contact.terrain
            refresh = terrain is not None and position != contact.position
            if refresh:
                terrain = blocks.terrain_proof()
            with (
                blocks._track_navigation_terrain(terrain) if refresh else nullcontext()
            ):
                clear = blocks.terrain.level_walk_clearance(feet, feet)
            if clear is True:
                self.contact = replace(contact, position=position, terrain=terrain)
                return
        if self.contact is contact:
            self.contact = None

    def _release_step(self, blocks, release: _IdleFallRelease) -> PlayerSimulationState | Literal[False]:
        """Simulate one neutral frame from a current landing or tread release."""
        actor = self._actor
        if release.forward is None:
            # Only coast on the exact dry floor just reached by a
            # submitted collision step. Never turn this into authority.
            if (
                not release.grounded
                or release.revision != blocks._navigation_revision
                or actor._motion.velocity != release.velocity
            ):
                self.release = None
                return False
        else:
            vx, _, vz = release.velocity
            dx, dz = release.forward
            # Only the low-speed carry along the verified tread is modeled on release.
            if vx * dx + vz * dz < 0 or abs(vx * dz - vz * dx) >= _REST_SPEED:
                return False
        x, eye_y, z = release.position
        state = _capture_pose(
            blocks,
            (x, eye_y - 1.62, z),
            (0.6, 1.8),
            actor._rotation[1],
            ordinary=True,
            on_ground=release.grounded,
            velocity=release.velocity,
        )
        if not isinstance(state, PlayerSimulationState):
            return False
        if release.forward is None:
            step = _simulate_dry_step(state, PlayerSimulationControls())
            if (
                not isinstance(step, PlayerSimulationState)
                or not step.on_ground
                or step.feet_position[1] != release.floor
                or not all(
                    cell[::2] in release.columns
                    for cell in _walking_footprint(
                        actor._foot_cell(release.position)[1],
                        step.feet_position[0],
                        step.feet_position[2],
                    )
                )
                or blocks.terrain.level_walk_clearance(
                    state.feet_position, step.feet_position
                )
                is not True
            ):
                return False
            return step
        coast = _ordinary_coast(state, release.floor)
        if not coast or any(
            (
                math.floor(step.feet_position[0]),
                math.floor(step.feet_position[2]),
            )
            not in release.columns
            for _, step in coast
        ):
            return False
        return coast[0][1]

    def step(self) -> PlayerSimulationState | Literal[False] | None:
        actor = self._actor
        blocks = actor._predicted_jump_blocks
        release = self.release
        if not self.fall_allowed(blocks):
            self.release = None
            return None
        if release is not None:
            if (
                release.position is actor._positions.input_origin
                and release.grounding is actor._reports.server_grounding
                and release.pose == actor._ordinary_prediction_pose()
            ):
                return self._release_step(blocks, release)
            self.release = None
        vx, vy, vz = actor._motion.velocity
        if (
            not all(map(math.isfinite, (vx, vy, vz)))
            or vy >= 0
            or math.hypot(vx, vz) >= _REST_SPEED / _GROUND_FRICTION
        ):
            return None
        if (
            -vy
            > _JUMP_GRAVITY * _JUMP_VERTICAL_DRAG / (1 - _JUMP_VERTICAL_DRAG)
            + _POSE_TOLERANCE
        ):
            return False
        x, eye_y, z = actor._positions.input_origin
        feet = x, eye_y - 1.62, z
        if not all(map(math.isfinite, feet)):
            return None

        def sweep(point, delta):
            lower = math.floor(point[1] + delta - 0.5 - _POSE_TOLERANCE)
            start = _capture_pose(
                blocks,
                point,
                (0.6, 1.8),
                actor._rotation[1],
                ordinary=True,
                on_ground=False,
                velocity=(0.0, delta, 0.0),
                terrain_origin=(math.floor(x) - 2, lower, math.floor(z) - 2),
            )
            if not isinstance(start, PlayerSimulationState):
                return False
            return _simulate_dry_step(
                start, PlayerSimulationControls(), gravity=0.0, vertical_drag=1.0
            )

        lower = math.floor(feet[1] + vy - 0.5 - _POSE_TOLERANCE)
        upper = math.ceil(feet[1] + 1.8 + 0.0625)
        if vx or vz:
            # Scope this new carry to a real current falling correction and
            # its immediately provable landing; don't extrapolate unknown
            # airborne lateral travel or reuse stale reported velocity.
            grounding = actor._reports.server_grounding
            if (
                grounding is None
                or actor._positions.input_origin is not grounding[2]
                or actor._motion.velocity != grounding[3]
            ):
                return None
            if upper - lower > _CAPTURE_HEIGHT:
                return False
            terrain_origin = math.floor(x) - 2, lower, math.floor(z) - 2
            terrain = _capture_terrain(
                blocks, feet, (0.6, 1.8), ordinary=True, origin=terrain_origin
            )
            normalized = _collision_pose(terrain, feet)
            if normalized is None or math.dist(feet, normalized) > _POSE_TOLERANCE:
                return False
            start = _capture_pose(
                blocks,
                normalized,
                (0.6, 1.8),
                actor._rotation[1],
                ordinary=True,
                on_ground=False,
                velocity=(vx, vy, vz),
                terrain_origin=terrain_origin,
            )
            if not isinstance(start, PlayerSimulationState):
                return False
            step = _simulate_dry_step(start, PlayerSimulationControls())
            if not isinstance(step, PlayerSimulationState):
                return False
            if not step.on_ground:
                return None
            if (
                blocks.terrain.level_walk_clearance(step.feet_position, step.feet_position)
                is not True
            ):
                return False
            return step
        # A terminal-speed sweep can span eight layers. Clip it in geometric
        # order using bounded snapshots, then apply gravity once for this tick.
        if upper - lower > _CAPTURE_HEIGHT:
            step = sweep(feet, vy / 2)
            if isinstance(step, PlayerSimulationState) and not step.on_ground:
                step = sweep(step.feet_position, feet[1] + vy - step.feet_position[1])
        else:
            step = sweep(feet, vy)
        if not isinstance(step, PlayerSimulationState):
            return False
        if step.on_ground:
            return step
        return replace(step, velocity=(0.0, _jump_step(feet[1], -math.inf, vy)[1], 0.0))
