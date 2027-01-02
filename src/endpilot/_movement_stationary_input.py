"""Stationary Input within one Movement input owner."""

import asyncio
import math

from typing import Literal
from .navigation import (
    _STANDING_HEAD_HEIGHT,
    Point,
)
from .simulation import (
    _REST_SPEED,
    PlayerSimulationState,
    _capture_simulation_pose,
)


from ._movement_types import (
    MovementState
)


class StationaryInput:
    @property
    def input_position(self) -> tuple[float, float, float] | None:
        """Current input origin, rebased by each server position observation."""
        return self._positions.input_origin

    def _actor_interaction_origin(self) -> tuple[float, float, float]:
        self._require_input()
        position = self._positions.input_origin
        if not self._ray_pose_current or position is None or not all(map(math.isfinite, position)):
            raise RuntimeError("player position is not synchronized")
        return position

    @property
    def observed_feet_position(self) -> tuple[float, float, float] | None:
        """Latest trusted server position in the current dimension, at feet height."""
        position = self.position
        if (position is None or not self._can_send_input or self.raycast_pose[0] is None
                or not all(map(math.isfinite, position))):
            return None
        ride_epoch = self._entities._own_unmounted_epoch if self._entities else 0
        if ride_epoch is None or self._observed_feet_ride_epoch != ride_epoch:
            return None
        x, y, z = position
        return x, y - 1.62, z

    @property
    def nearby_origin(self) -> Point | None:
        """Rank nearby observations from the current synchronized input feet."""
        if self.observed_feet_position is None:
            return None
        feet = self._input_feet()
        return feet if feet is not None and all(map(math.isfinite, feet)) else None

    @property
    def swimming(self) -> bool | None:
        return self._swimming

    def _input_feet(self) -> Point | None:
        if self.input_position is None:
            return None
        x, y, z = self.input_position
        return x, y - 1.62, z

    def _movement_pending(self, *, navigation_owned=False) -> bool:
        # A pickup may end navigation between the lip and the first fall
        # correction. A neutral input vector alone cannot establish rest.
        landing = self._motion.pending_landing
        grounded = self._reports.ground_correction_tick
        return not self._stationary_motion(navigation_owned=navigation_owned) or (
            landing is not None and (grounded is None or grounded < landing[0])
        )

    @property
    def state(self) -> MovementState:
        feet = self._input_feet()
        moving = self._movement_pending()
        flags = self.packets.protocol.binding.ActorFlags
        contact = self._idle_motion.contact
        predicted_support_contact = (True if contact is not None and self._idle_motion.contact_proven(contact)
                                     else None)
        return MovementState(feet, self._motion.velocity, self._reports.observed_ground, self._reports.correction_count,
                             moving, self._sprint_key, self._sprinting, self._sneaking,
                             self._actor_flag(flags.GLIDING), self._actor_flag(flags.CRAWLING),
                             predicted_support_contact, self._positions.observation)

    @staticmethod
    def _idle_ground_delta(vy):
        # Grounded vanilla corrections can carry one tick of idle gravity.
        return not vy or math.isclose(vy, -0.0784, abs_tol=1e-6)

    def _ground_correction_at_rest(self, velocity):
        # A neutral input may already have cleared that delta locally.
        vx, vy, vz = velocity
        return (not vx and not vz and self._idle_ground_delta(vy)
                and self._motion.velocity in ((0., 0., 0.), velocity))

    def _capture_simulation_state(self, blocks, body_size: tuple[float, float]) -> PlayerSimulationState | None:
        observation = self._positions.observation
        if (observation is None or observation.source not in ("MovePlayer", "CorrectPlayerMovePrediction")
                or observation.position != self._positions.input_origin or self._input_source is not None
                or self._motion.unconfirmed_ground_release_tick is not None
                or self._action_lock.locked() or self._active_done is not None or self._sending_rotation is not None
                or self._look_submission is not None or self._reports.teleport_pending is not None
                or self._motion.jump.floor is not None or self._motion.pending_landing is not None
                or self._motion.jump_was_pressed or self._move_target is not None
                or any(self._manual_vector or ()) or self._held_controls or any(self._motion.jump.sprint_extra)
                or self._sneaking or self._sprint_key or self._sprinting or self._sprint_release_pending
                or self._pose_candidate is not None or self._pose_intents or self._pending_glide_starts
                or (self._swim_submitted is not None and self._swim_submitted[1])
                or not math.isclose(self._movement_speed, 0.1, abs_tol=1e-6, rel_tol=0)):
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if self._actor_flag(flags.SPRINTING) is not False or self._entity_cursor_pose() is None:
            return None
        ground_velocity = (0.0, 0.0, 0.0)
        if observation.source == "CorrectPlayerMovePrediction":
            grounding = self._reports.server_grounding
            if (grounding is None or self._reports.ground_correction_tick != self._reports.last_correction_tick
                    or grounding[:3] != (self._reports.last_correction_tick, True, observation.position)):
                return None
            ground_velocity = grounding[3]
        if not self._ground_correction_at_rest(ground_velocity):
            return None
        x, eye_y, z = observation.position
        yaw = self._rotation[1]
        if not math.isfinite(yaw):
            return None
        return _capture_simulation_pose(blocks, (x, eye_y - 1.62, z), body_size, yaw)

    @property
    def raycast_pose(self) -> tuple[tuple[float, float, float] | None, tuple[float, float]]:
        """Eye and rotation used to form a client input frame."""
        eye = self._positions.input_origin if self._ray_pose_current and not self._vehicles.controls_boat else None
        return eye, self._rotation

    async def _await_stationary_block_input(self, blocks, deadline: float, *, validate) -> None:
        """Wait for the same pose witness used to admit the block click."""
        epoch = self._dimension_epoch, self._reports.pose_generation
        loop = asyncio.get_running_loop()
        async with asyncio.timeout_at(deadline):
            while True:
                if loop.time() >= deadline:
                    raise TimeoutError("stationary block input was not proven before opening")
                self._require_input()
                if epoch != (self._dimension_epoch, self._reports.pose_generation):
                    raise RuntimeError("idle motion unavailable before interaction")
                validate()
                if self._stationary_block_feet(blocks) is not None:
                    return
                if (self._active_done is not None or self._move_target is not None
                        or self._held_controls or self._manual_vector is not None
                        or self._input_source is not None or self._stop_requested
                        or not self._can_send_input or self._server_disconnected):
                    raise RuntimeError("idle motion unavailable before interaction")
                await self._clock.wait_ticks(1)

    def _stationary_motion(self, *, navigation_owned=False) -> bool:
        # Public/interaction callers count active navigation as moving, even
        # between its frames. Only its own synchronous launch may examine rest.
        owner = (self._active_done is not None and self._action_lock.locked()
                 if navigation_owned else self._active_done is None)
        return (owner and self._move_target is None
                and self._motion.unconfirmed_ground_release_tick is None
                and not any(self._manual_vector or ())
                and not any(abs(value) >= _REST_SPEED for value in self._motion.velocity))

    def _stationary_interaction_pose(self, blocks, *, navigation_owned=False) -> tuple[int, int, Point] | None:
        """Common input facts. Grounding and geometry depend on the action."""
        feet = self._input_feet()
        if (feet is None or not all(map(math.isfinite, feet))
                or not self._stationary_motion(navigation_owned=navigation_owned)
                or self._ordinary_prediction_pose() is None or blocks._player_game_type != "SURVIVAL"
                or self._input_source is not None or self._incompatible_pose()
                or self._gliding_or_crawling() or self._swimming or self._sneaking
                or self._sprint_key or self._sprinting
                or self._vehicles.controls_boat or self._vehicles.controls_horse
                or self._awaiting_dismount_pose
                or self._held_controls or self._sprint_release_pending or self._sneak_release_pending
                or self._reports.teleport_pending is not None or self._motion.pending_landing is not None
                or self._motion.jump.floor is not None or self._motion.jump_was_pressed
                or any(self._motion.jump.sprint_extra)
                or self._positions.sequence == self._reports.external_motion_position_sequence):
            return None
        return self._reports.pose_generation, self._reports.prediction_pose_revision, feet

    def _stop_pose_stamp(self) -> tuple[int, ...]:
        return (self._dimension_epoch, self._reports.pose_generation, self._reports.prediction_pose_revision,
                self._positions.sequence, self._reports.correction_count, self._positions.origin_revision)

    def _stationary_block_feet(self, blocks) -> Point | None:
        if self._reports.observed_ground is False:
            # A current local landing proves clearance even with an old airborne bit.
            pose = self._stopped_input_pose(blocks, owner="idle")
            return pose[2] if pose is not None and blocks.terrain.dry_footprint(pose[2]) else None
        eye = self.raycast_pose[0]
        if (eye is None or not all(map(math.isfinite, eye)) or not self._can_send_input
                or self._reports.teleport_pending is not None or self._action_lock.locked()
                or self._held_controls or not self._stationary_motion() or not self._standard_ground_motion(blocks)):
            return None
        return self._input_feet()

    def _capture_stationary_block_input(self, blocks):
        eye, stamp = self.input_position, self._stop_pose_stamp()

        def read_current():
            if self.input_position != eye or stamp != self._stop_pose_stamp():
                return False, None
            feet = self._stationary_block_feet(blocks)
            return feet is not None, feet

        return eye, read_current

    def _stopped_input_pose(
        self, blocks, *, owner: Literal["observer", "idle", "mining", "navigation"],
    ) -> tuple[int, int, Point] | None:
        """Read the current owner and ground source once, before testing the required footprint."""
        pose = self._stationary_interaction_pose(blocks, navigation_owned=owner == "navigation")
        observation = self.position_observation
        if (pose is None or observation is None
                or self._action_lock.locked() != (owner in ("mining", "navigation"))
                or not self._standard_ground_motion(blocks)):
            return None
        ground = self._reports.observed_ground
        if ground is not True and self._stop_requested:
            if owner != "observer" or self._completed_stop_pose != self._stop_pose_stamp():
                return None
        if ground is False:
            # A local landing may supersede the velocity of the last airborne correction.
            if not self._idle_motion.settled_contact(blocks):
                return None
        elif self._motion.fall_velocity is not None:
            return None
        if ground is None and (observation.source not in ("Respawn", "MovePlayer")
                               or self._unreported_ground_pose(blocks) is None):
            return None
        return pose

    def navigation_origin_feet(self, blocks) -> Point | None:
        """A retained local landing may start navigation without proving full support."""
        if self._reports.observed_ground is not None or not self._idle_motion.released_origin_current(blocks):
            return None
        pose = self._stopped_input_pose(blocks, owner="observer")
        return None if pose is None else pose[2]

    def stationary_supported_feet(self, blocks) -> Point | None:
        return self._supported_stop_feet(blocks, owner="observer")

    def _supported_stop_feet(self, blocks, *, owner):
        pose = self._stopped_input_pose(blocks, owner=owner)
        if pose is None:
            return None
        feet = pose[2]
        # Ordinary rest tolerance still permits measurable drift on ice.
        still = not any(self._motion.velocity)
        if (blocks.terrain.dry_footprint(feet, allow_ice=still)
                and blocks.terrain.level_walk_clearance(feet, feet) is True):
            return feet
        return None

    def _supported_stationary_input(self, blocks, *, owner):
        """Navigation launches and mining bind the player to one specific support cell."""
        pose = self._stopped_input_pose(blocks, owner=owner)
        if pose is None or not blocks.terrain.centered_dry_stance(
                self._foot_cell(self.input_position), pose[2], exact=True):
            return None
        return pose

    def _mining_stance(self, blocks, stand, *, input_owned, strict):
        """Fixed-face mining can use an established contact at the requested cell."""
        if not strict and self._motion.fall_velocity is None:
            contact = self._idle_motion.contact
            if self._reports.observed_ground is True or (contact is not None and self._idle_motion.contact_proven(contact)):
                pose = self._stationary_interaction_pose(blocks)
                if pose is None or not blocks.terrain.centered_dry_stance(stand, pose[2], exact=False):
                    return None
                return pose
        return self._supported_stationary_input(blocks, owner="mining" if input_owned else "idle")

    def _stationary_mining_pose(self):
        eye, rotation = self.raycast_pose
        if (eye is None or not all(map(math.isfinite, eye)) or self._motion.jump.floor is not None
                or self._motion.unconfirmed_ground_release_tick is not None):
            return None
        directions = self._manual_directions()
        if directions is not None and (any(directions) or self._motion.velocity[0] or self._motion.velocity[2]):
            return None
        dx, dz = self._motion.jump.sprint_extra
        if dx or dz:
            # Sprint-jump drag can outlive any change to the float32 input position.
            x, y, z = eye
            vec = self.packets.protocol.binding.Vec3
            if vec(x=x + dx, y=y, z=z + dz) != vec(x=x, y=y, z=z):
                return None
        return eye, rotation

    def _entity_input_cursor_pose(self) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
        """Current ordinary input ray, distinct from the observed grounded head."""
        eye, rotation = self.raycast_pose
        if (eye is None or not self._can_send_input or self._reports.teleport_pending is not None
                or self._awaiting_dismount_pose or self._vehicles.controls_horse
                or self._positions.sequence == self._reports.external_motion_position_sequence
                or self._incompatible_pose() or self._gliding_or_crawling() or self._swimming):
            return None
        return eye, rotation

    def _entity_cursor_pose(self) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
        """Observed ordinary player head position and current input facing."""
        feet = self.observed_feet_position
        if feet is None or self._reports.observed_ground is not True:
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if any(self._actor_flag(flag) is not False
               for flag in (flags.RIDING, flags.GLIDING, flags.SWIMMING, flags.SLEEPING, flags.CRAWLING)):
            return None
        sneaking = self._actor_flag(flags.SNEAKING)
        if sneaking != self._sneaking:
            return None
        x, y, z = feet
        return (x, y + (1.17 if sneaking else _STANDING_HEAD_HEIGHT), z), self._rotation
