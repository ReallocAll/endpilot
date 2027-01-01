"""Server Motion within one Movement input owner."""

import asyncio
import math

from ._movement_state import GroundMoveReport
from ._movement_idle import IdleFallContact
from ._movement_position import PositionObservation, packet_point as _packet_point
from ._route_motion import (
    _PlayerCorrection,
)
from .block_raycast import _float32
from .navigation import (
    Point,
)
from .player_state import swimming_metadata


from ._movement_types import (
    _matches_landing, _ACTOR_FLAGS, _ACTOR_FLAGS_EXTENDED
)


class ServerMotion:
    @property
    def position(self) -> Point | None:
        report = self._positions.observation
        return report.position if report else None

    @property
    def position_observation(self) -> PositionObservation | None:
        return self._positions.observation

    def _accept_position(self, position, source, *, preserved_contact: IdleFallContact | None = None,
                         preserved_grounding: _PlayerCorrection | None = None,
                         drop_predicted_position_state: bool = False) -> None:
        self._reports.discard_move_landing()
        if source != "CorrectPlayerMovePrediction" or drop_predicted_position_state:
            self._reports.jump_descent_correction = None
        self._discard_predicted_jump()
        self._idle_motion.clear_on_observation()
        if drop_predicted_position_state or (self._motion.predicted_descent is not None
                and (source != "CorrectPlayerMovePrediction" or self._motion.predicted_descent.landed)):
            self._motion.predicted_descent = None
        self._positions.observe(position, source)
        if preserved_contact is not None and preserved_grounding is not None:
            self._idle_motion.rebase_observed_contact(preserved_contact, position, preserved_grounding)

    def _observe_ground_release(self, grounding: _PlayerCorrection) -> None:
        self._motion.observe_ground_release(grounding, self._reports.pose_generation)

    def _confirm_ground_release_from_grounding(self) -> bool:
        return self._motion.confirm_held_release(self._reports.server_grounding, self.position, self._tick)

    def _on_packet(self, raw, *, startup: bool = False):
        b = self.packets.protocol.binding
        packet_id = raw.packet_id
        if packet_id == b.DisconnectPacket.ID:
            # A kick may arrive before the transport itself closes.
            self._end_session()
            return
        correction_id = b.packet_id("CorrectPlayerMovePredictionPacket")
        if packet_id in (b.MovePlayerPacket.ID, correction_id,
                         b.packet_id("ServerPlayerPostMovePositionPacket")):
            if packet_id != b.MovePlayerPacket.ID:
                self._reports.travel_reports += 1
            if self._respawn_pending:
                return
            packet = self.packets.protocol.decode(raw)
            if packet_id == b.MovePlayerPacket.ID:
                self._observe_move(packet)
            elif packet_id == correction_id:
                self._observe_correction(packet)
            else:
                self._observe_post_move(packet)
        elif packet_id == b.SetActorMotionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.runtime_id) == self.player_id and any((packet.motion.x, packet.motion.y, packet.motion.z)):
                self._reports.impulse(self._positions.sequence, self._tick)
                self._invalidate_prediction_pose()
        elif packet_id == b.UpdateAttributesPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.runtime_id) == self.player_id:
                self._observe_movement_speed(packet)
        elif packet_id == b.SetActorDataPacket.ID:
            self._observe_actor_pose(self.packets.protocol.decode(raw), b, startup=startup)
        elif packet_id == b.RespawnPacket.ID:
            self._observe_respawn(self.packets.protocol.decode(raw), b, startup=startup)
        elif packet_id == b.ChangeDimensionPacket.ID:
            self._observe_dimension(self.packets.protocol.decode(raw))

    def _observe_move(self, packet) -> None:
        if int(packet.player_id) != self.player_id:
            return
        reports = self._reports
        reports.travel_reports += 1
        reports.ground_move = None
        reset = int(packet.reset_position)
        own_exit_pose = not packet.riding_id and reset != 3
        if self._awaiting_dismount_pose and not own_exit_pose:
            return
        tick = int(getattr(packet, "tick", 0))
        grounding = reports.server_grounding
        ground_move = (own_exit_pose and reset == 0 and packet.on_ground
                       and (tick == 0 or reports.last_correction_tick < tick < self._tick))
        reports.observed_ground = bool(packet.on_ground)
        if packet.on_ground:
            self._motion.fall_velocity = None
        position = _packet_point(packet.pos)
        if reset == 2:
            self._observe_teleport(packet, position)
        self._accept_position(position, "MovePlayer")
        if self.route_signals.observe_travel_position is not None and own_exit_pose and reset != 2:
            self.route_signals.observe_travel_position(None, bool(packet.on_ground), self.position, 0.0)
        self._sync_observed_position(unmounted=own_exit_pose, ride_valid=own_exit_pose)
        if ground_move:
            reports.ground_move = GroundMoveReport(
                tick, reports.travel_reports, self._positions.observation, grounding,
                grounding is not None and not grounding[1] and (tick == 0 or tick > grounding[0])
                and self._grounded_move_pose(),
            )

    def _observe_teleport(self, packet, position: Point) -> None:
        pitch, yaw = float(packet.rot.x), float(packet.rot.y)
        if math.isfinite(pitch) and math.isfinite(yaw):
            self._set_facing(pitch, yaw)
            self._last_submitted_rotation = None
            self._sending_rotation = None
        self._positions.origin_revision += 1
        self._reports.teleport_pending = self._tick
        self._teleport_speed_anchor = (int(packet.tick) + 1, self._positions.sequence + 1) if hasattr(packet, "tick") else None
        self._swim_epoch += 1
        self._swim_submitted = None
        self.route_signals.water_swim_tick = None
        self._reports.last_correction_tick = self._tick - 1
        self._motion.reset_ground_release()
        # A teleport supplies the new position before travel runs there.
        if not packet.on_ground:
            self._reports.observed_ground = None
        self._reports.server_grounding = None
        self._motion.fall_velocity = None
        self._motion.reset_velocity()
        # A rejected move can reassert the last position and facing.
        if self.position != position:
            self._move_target = None
        self._finish_jump()
        self._motion.pending_landing = None

    def _observe_correction(self, packet) -> None:
        # Before vehicle rewinds the only correction was for the player.
        prediction_type = int(getattr(packet, "prediction_type", 0))
        if prediction_type == 1:
            self._vehicles.observe_boat_correction(packet, next_input_tick=self._tick)
            return
        if prediction_type != 0:
            return
        self._reports.correction_count += 1
        tick = int(packet.tick)
        if tick <= self._reports.last_correction_tick or tick >= self._tick:
            # Stock can pair a teleport with a grounded rest report for the preceding tick.
            # It confirms rest at the new anchor without making that tick a movement correction.
            if (self._reports.teleport_pending is not None and self._teleport_speed_anchor == (tick, self._positions.sequence)
                    and self._reports.observed_ground is True and packet.on_ground
                    and self.position == (packet.pos.x, packet.pos.y, packet.pos.z)
                    and not any((packet.pos_delta.x, packet.pos_delta.y, packet.pos_delta.z))):
                pose = self._ground_speed_pose()
                if pose is not None:
                    self._teleport_speed_rest = self._positions.sequence, pose
            return
        own_exit_pose = self._vehicles.player_correction_current(tick)
        if not own_exit_pose:
            return
        on_ground = bool(packet.on_ground)
        corrected = _packet_point(packet.pos)
        preserved_contact = None
        drop_predicted_position_state = False
        zero_delta = not any((packet.pos_delta.x, packet.pos_delta.y, packet.pos_delta.z))
        if not on_ground and zero_delta and self._idle_motion.contact is not None:
            drop_predicted_position_state = True
            contact = self._idle_motion.contact
            position = self._positions.input_origin
            if (position is not None and position is contact.position
                    and all(_float32(a) == b for a, b in zip(position, corrected))
                    and self._idle_motion.contact_proven(contact)):
                preserved_contact = contact
        self._motion.accept_correction(_packet_point(packet.pos_delta), on_ground=on_ground)
        self._reports.correct(tick, on_ground, corrected, self._motion.velocity)
        self._observe_ground_release(self._reports.server_grounding)
        if self.route_signals.observe_travel_position is not None:
            self.route_signals.observe_travel_position(tick, on_ground, corrected, self._motion.velocity[1])
        if on_ground:
            if self._motion.jump.tick is not None and tick >= self._motion.jump.tick:
                self._finish_jump()
            if self._motion.pending_landing is not None and _matches_landing(self._motion.pending_landing, tick, packet.pos):
                self._motion.pending_landing = None
            if self._motion.landing_candidate is not None and _matches_landing(self._motion.landing_candidate, tick, packet.pos):
                self._motion.landing_candidate = None
        # Keep the correction's pose identity so flight replay can detect a later update.
        self._accept_position(
            corrected, "CorrectPlayerMovePrediction", preserved_contact=preserved_contact,
            preserved_grounding=self._reports.server_grounding if preserved_contact is not None else None,
            drop_predicted_position_state=drop_predicted_position_state,
        )
        self._sync_observed_position(unmounted=own_exit_pose, ground_tick=tick if on_ground else None)

    def _observe_post_move(self, packet) -> None:
        self._accept_position(_packet_point(packet.pos), "ServerPlayerPostMovePosition")
        if self.route_signals.observe_travel_position is not None:
            self.route_signals.observe_travel_position(None, None, self.position, 0.0)
        self._sync_observed_position()

    def _observe_actor_pose(self, packet, b, *, startup: bool) -> None:
        if int(packet.id) == self.player_id and (startup or not self._respawn_pending):
            was_crawling = self._actor_flag(b.ActorFlags.CRAWLING)
            observed = swimming_metadata(packet, b)
            stale_swimming = False
            if observed is not None:
                tick = int(getattr(packet, "tick", 0))
                stale_swimming = (self.route_signals.water_swim_tick is not None
                                  and tick < max(self.route_signals.water_swim_tick, self._swim_metadata_tick))
                if not stale_swimming:
                    self._swimming = observed
                    self._swim_metadata_tick = tick
                    if observed and (self._reports.ground_move is not None and self._reports.ground_move.fall_landing):
                        self._invalidate_prediction_pose()
            for entry in packet.packed_items.data:
                index = int(entry.id)
                if index in (_ACTOR_FLAGS, _ACTOR_FLAGS_EXTENDED) and isinstance(entry.payload, b.DataItemInt64Payload):
                    flags = int(entry.payload.value)
                    if stale_swimming and index == _ACTOR_FLAGS:
                        swim_bit = 1 << int(b.ActorFlags.SWIMMING)
                        flags = (flags & ~swim_bit) | (swim_bit if self._swimming is True else 0)
                    self._actor_flag_words[index] = flags
                    if ((self._predicted_jump_blocks is not None or self._motion.predicted_descent is not None)
                            and self._nonordinary_prediction_flags()):
                        self._invalidate_prediction_pose()
                    flag = b.ActorFlags.GLIDING if index == _ACTOR_FLAGS else b.ActorFlags.CRAWLING
                    self._observe_pose_intent(flag)
            if was_crawling is not True and self._actor_flag(b.ActorFlags.CRAWLING) is True:
                self._invalidate_prediction_pose()
            if self._motion.predicted_jump is not None and not self._standing_jump_pose():
                self._discard_predicted_jump()

    def _observe_respawn(self, packet, b, *, startup: bool) -> None:
        if not hasattr(packet, "state"):
            self._accept_position(_packet_point(packet.pos), "Respawn")
            self._sync_observed_position()
            return
        if packet.runtime_id not in (0, self.player_id) or packet.state not in (
            b.PlayerRespawnState.SEARCHING_FOR_SPAWN, b.PlayerRespawnState.READY_TO_SPAWN,
        ):
            return
        self._finish_look()
        self._respawn_pending = packet.state == b.PlayerRespawnState.SEARCHING_FOR_SPAWN
        # Before the first position has been negotiated, login's buffered
        # SEARCHING packets suspend input but do not cancel a gameplay action.
        # Do not clear an earlier stop on READY: the same packet also completes
        # real death and dimension transitions.
        negotiating_initial_position = (
            startup and self._positions.sequence == 0 and self._dimension_epoch == 0
            and self._ticker is None and self._active_done is None and not self._action_lock.locked()
            and self.route_signals.edit is None and self._motion.unconfirmed_ground_release_tick is None
        )
        # Initial negotiation retains metadata for the newly announced actor.
        self._reset_player_pose(keep_actor_flags=startup)
        self._motion.jump_was_pressed = False
        if self._respawn_pending:
            if not negotiating_initial_position:
                self._stop_requested = True
            self.route_signals.cancel_edit()
            self._positions.suspend()
            self._ray_pose_current = False
            self._updated.clear()
            return
        self._accept_position(_packet_point(packet.pos), "Respawn")
        self._sync_observed_position()

    def _reset_player_pose(self, *, keep_actor_flags=False):
        """Respawn and dimension changes invalidate the entire old movement anchor."""
        self._flight.reset()
        self._clear_swimming()
        self._reports.teleport_pending = None
        self._reports.reset_grounding(self._tick - 1)
        self._motion.reset_ground_release()
        self._clear_pose_observations(keep_actor_flags=keep_actor_flags)
        self._motion.reset_velocity()
        self._clear_manual_input()
        self._vehicles.clear_horse()
        self._finish_jump()
        self._motion.pending_landing = None

    def _observe_dimension(self, packet) -> None:
        self._finish_look()
        self._dimension_epoch += 1
        self._reset_player_pose()
        self._ray_pose_current = False
        self._stop_requested = True
        self.route_signals.cancel_edit()
        self._respawn_pending = self._respawn_pending or packet.respawn
        if self._respawn_pending or (hasattr(packet, "loading_screen_id") and packet.loading_screen_id is None):
            # A death return may place the player at a temporary loading coordinate.
            self._positions.clear()
            self._updated.clear()
        else:
            self._accept_position(_packet_point(packet.pos), "ChangeDimension")
            self._positions.set_origin(self.position)
            self._updated.set()

    def _sync_observed_position(self, *, unmounted=False, ride_valid=True, ground_tick=None) -> None:
        if not ride_valid:
            self._observed_feet_ride_epoch = None
        else:
            self._observed_feet_ride_epoch = self._entities._own_unmounted_epoch if self._entities else 0
        self._positions.set_origin(self.position)
        if not self._ray_pose_current:
            # The first position in the new dimension supersedes the old step.
            self._motion.pending_landing = None
        self._ray_pose_current = True
        self._reports.ground_correction_tick = ground_tick
        self._awaiting_dismount_pose = False
        self._updated.set()
        self._vehicles.observe_player_pose(unmounted=unmounted)

    async def _ensure_input_origin(self) -> None:
        if self._positions.input_origin is None:
            await self.wait_for_position_sync()

    async def wait_for_position_sync(self, timeout: float | None = 15) -> tuple[float, float, float]:
        """Wait for a server position, or fail promptly if the stream is lost."""
        reader = getattr(self.packets, "_reader_task", None)
        async with asyncio.timeout(timeout):
            while not self._updated.is_set():
                if reader is None:
                    await self._updated.wait()
                elif reader.done():
                    raise ConnectionError("packet reader stopped while waiting for position") from (
                        None if reader.cancelled() else reader.exception())
                else:
                    ready = asyncio.create_task(self._updated.wait())
                    try:
                        await asyncio.wait((ready, reader), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        ready.cancel()
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._respawn_pending:
            raise ConnectionError("movement is waiting for the player to respawn")
        return self.position
