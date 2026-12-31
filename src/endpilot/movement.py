"""Single session owner for movement, clock-driven input, and stop/close."""

import asyncio
from collections import deque
from collections.abc import Callable
from time import perf_counter_ns
from typing import TYPE_CHECKING, NoReturn

from ._movement_intent import ControlIntent, FrameIntent, InteractionInput, JumpIntent, MotionOverride, Steering, SubmissionChecks
from ._movement_state import LocalMotion, ServerReports
from ._movement_idle import IdleMotion
from ._movement_flight import FlightControl, FlightResult as FlightResult
from ._movement_position import PositionObservation as PositionObservation, PositionSync
from ._movement_vehicle import VehicleInput
from ._route_state import (
    RouteSignals,
)
from .client_clock import ClientClock, _next_input_slot, _skip_expired_input_slots
from .entities import Entities

if TYPE_CHECKING:
    from .blocks import Blocks


from ._movement_types import (
    _LookSubmission, PredictionStep as PredictionStep, BlockApproach as BlockApproach,
    ForwardInput as ForwardInput, MovementState as MovementState, StanceSnapshot as StanceSnapshot, _PoseIntent, _NavigationGroundSpeed,
    PredictedLanding as PredictedLanding, _Control as _Control,
)
from ._movement_frame import FrameWriter


from ._movement_pose_evidence import PoseEvidence
from ._movement_server_motion import ServerMotion
from ._movement_stationary_input import StationaryInput
from ._movement_facing import Facing
from ._movement_player_controls import ManualControls
from ._movement_entity_approach import EntityApproach
from ._movement_navigation_footing import NavigationFooting
from ._movement_route_admission import RouteAdmission


class Movement(FrameWriter, PoseEvidence, ServerMotion, StationaryInput, Facing, ManualControls, EntityApproach, NavigationFooting, RouteAdmission):
    def __init__(self, packets, player_id, *, input_source: Callable[[], ForwardInput] | None = None,
                 on_input_sent: Callable[[int, int], None] | None = None, clock: ClientClock | None = None,
                 prediction_enabled: bool = True, movement_speed: float | None = None,
                 entities: Entities | None = None, _dimensions=None,
                 _gap_jump_allowed: Callable[[], bool] | None = None,
                 _speed_effect_walk_allowed: Callable[[float], bool] | None = None,
                 _jump_boost_level: Callable[[], int | None] | None = None,
                 _ascent_jump_boost: Callable[[], int | None] | None = None,
                 _navigation_air_supply: Callable[[], int | None] | None = None,
                 _navigation_hunger: Callable[[], float | None] | None = None,
                 _prediction_flying: Callable[[], bool] | None = None,
                 _on_input_clock_failure: Callable[[Exception], None] | None = None):
        self.packets = packets
        self.player_id = int(player_id)
        self._clock = ClientClock() if clock is None else clock
        self._dimensions = _dimensions
        self._on_input_clock_failure = _on_input_clock_failure
        self._input_source = input_source
        self._input_owner = None
        self._owned_dry = None
        self._last_input_ns = 0
        self._prediction_enabled = prediction_enabled
        self._on_input_sent = on_input_sent
        self._gap_jump_allowed = _gap_jump_allowed
        self._speed_effect_walk_allowed = _speed_effect_walk_allowed
        self._jump_boost_level = _jump_boost_level
        self._ascent_jump_boost = _ascent_jump_boost
        self._navigation_air_supply = _navigation_air_supply
        self._navigation_hunger = _navigation_hunger
        self._prediction_flying = _prediction_flying
        self._prediction_observers: dict[object, Callable[[PredictionStep], None]] = {}
        self._positions = PositionSync()
        self._reports = ServerReports()
        self._motion = LocalMotion()
        self.route_signals = RouteSignals()
        self._idle_motion = IdleMotion(self)
        self._actor_flag_words: dict[int, int] = {}
        self._pose_intents: dict[int, _PoseIntent] = {}
        self._pending_glide_starts = 0
        self._pose_candidate: tuple[int, _PoseIntent] | None = None
        self._flight = FlightControl(self)
        self._manual_vector: tuple[float, float] | None = None
        self._held_controls: set[_Control] = set()
        self._move_target: tuple[float, float, float] | None = None
        self._movement_speed = 0.1 if movement_speed is None else movement_speed
        self._movement_speed_reported = movement_speed is not None
        self._movement_speed_tick = 0
        self._observed_sprint_speed_at = None
        self._observed_walk_speed_at = None
        self._ground_speed_inputs = deque(maxlen=3)
        self._ground_stop_input = None
        self._ground_speed_moved_sequence = None
        self._teleport_speed_anchor = None
        self._teleport_speed_rest = None
        self._navigation_ground_speed: _NavigationGroundSpeed | None = None
        self._rotation = (0.0, 0.0)  # pitch, yaw in degrees
        self._last_submitted_rotation: tuple[float, float] | None = None
        self._sending_rotation: tuple[float, float] | None = None
        self._look_submission: _LookSubmission | None = None
        self._ray_pose_current = False
        self._observed_feet_ride_epoch: int | None = None
        self._tick = 1
        self._input_attempts = self._motion_attempts = 0
        self._sneaking = False
        self._sneak_release_pending = False
        self._sprint_key = False
        self._sprinting = False
        self._sprint_release_pending = False
        self._swim_submitted: tuple[int, bool] | None = None
        self._swimming: bool | None = None
        self._swim_metadata_tick = 0
        self._swim_epoch = 0
        self._predicted_landing_observers: dict[object, Callable[[PredictedLanding], None]] = {}
        self._predicted_jump_blocks: Blocks | None = None
        self._dimension_epoch = 0
        self._updated = asyncio.Event()
        self._unsubscribe = None
        self._action_lock = asyncio.Lock()
        self._stop_requested = False
        self._explicit_stop_owner: tuple[asyncio.Event, int, int] | None = None
        self._completed_stop_pose: tuple[int, ...] | None = None
        self._active_done: asyncio.Event | None = None
        self._route_guard = None
        self._navigation_pose: asyncio.Task | None = None
        self._follow_target_id: int | None = None
        self._ticker: asyncio.Task | None = None
        self._closing = False
        self._server_disconnected = False
        self._server_disconnect_error = None
        self._entities = entities
        self._vehicles = VehicleInput(
            entities, lambda: packets.protocol.binding.ActorFlags, self._invalidate_dismount_pose,
        )
        self._awaiting_dismount_pose = False
        self._respawn_pending = False

    def _bind_player_input(self) -> None:
        self._input_owner = self.packets._claim_player_input()

    def start(self, *, _reader=None):
        if _reader is not None and _reader is not self.packets._reader_task:
            raise RuntimeError("movement requires its connection's play reader")
        self._unsubscribe = self.packets.subscribe_raw(self._on_packet)
        self._clock.start()
        reader = self.packets.start_receiving() if _reader is None else _reader
        if reader is not None:
            reader.add_done_callback(self._reader_ended)
        self._ticker = asyncio.create_task(self._run_inputs(reader))

    def _reader_ended(self, reader) -> None:
        self._prediction_observers.clear()
        self._vehicles.clear_horse()
        self._clear_pose_observations()
        if reader.cancelled() and self._ticker is not None:
            self._ticker.cancel()
        if self._on_input_clock_failure is None:
            self._clock.stop()

    @property
    def _changing_dimension(self) -> bool:
        return self._dimensions is not None and self._dimensions.active is not None

    @property
    def _can_send_input(self) -> bool:
        return (self._positions.input_origin is not None and not self._closing
                and not self._changing_dimension and not self._respawn_pending
                and (self._owned_dry is None or self._owned_dry.allows_ordinary_input()))

    def _require_input(self) -> None:
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._owned_dry is not None and not self._owned_dry.allows_ordinary_input():
            raise PermissionError("owned navigation requires a current observed pose")
        if self._changing_dimension:
            raise RuntimeError("player input is unavailable during a dimension transition")
        if self._respawn_pending:
            raise ConnectionError("movement is waiting for the player to respawn")

    async def _run_inputs(self, reader):
        last_tick = self._clock.tick
        eligible_ns = 0
        while True:
            last_tick = await self._clock.wait_until_tick(last_tick + 1)
            deadline_ns = self._clock.deadline_ns
            if (self._changing_dimension or self._respawn_pending or deadline_ns < eligible_ns
                    or (self._owned_dry is not None and not self._owned_dry.allows_ordinary_input())
                    or (not self._updated.is_set() and not self._vehicles.controls_boat)):
                continue
            waited_for_action = self._action_lock.locked()
            async with self._action_lock:
                # The reader's cancellation callback may still be waiting to run.
                if self._closing or (reader is not None and reader.cancelled()):
                    return
                if (self._changing_dimension or self._respawn_pending
                        or (self._owned_dry is not None and not self._owned_dry.allows_ordinary_input())
                        or (self._vehicles.active_boat() is None and not self._updated.is_set())):
                    continue
                eligible_ns = _skip_expired_input_slots(deadline_ns, perf_counter_ns())
                if eligible_ns != deadline_ns:
                    continue
                try:
                    if self._input_source is None:
                        hold = (self._motion.unconfirmed_ground_release_tick is not None
                                and "jump" not in self._held_controls and not any(self._manual_directions() or ()))
                        if hold:
                            tick = await self._send_input(FrameIntent(override=MotionOverride(hold_position=True)))
                        else:
                            tick = await self._send_input(FrameIntent(manual=ControlIntent(manual_input=True, idle_fall=True), jump=JumpIntent(jump_edge=not self._motion.jump_was_pressed)))
                    else:
                        frame = self._input_source()
                        self._set_facing(0.0, frame.yaw)
                        tick = await self._send_input(FrameIntent(manual=ControlIntent(supplied=frame), steering=Steering(forward=frame.distance > 0)))
                    if self._on_input_sent is not None:
                        self._on_input_sent(tick, perf_counter_ns())
                except Exception as error:
                    if self._on_input_clock_failure is None:
                        self._clock.stop(error)
                    else:
                        self._on_input_clock_failure(error)
                    raise
            eligible_ns = _next_input_slot(deadline_ns, perf_counter_ns(), contended=waited_for_action)

    async def send_item_use(self, transaction) -> int:
        """Serialize an item action in the same client-tick stream as movement."""
        async with self._action_lock:
            await self._ensure_input_origin()
            return await self._send_input(FrameIntent(payload=InteractionInput(item_use_transaction=transaction), manual=ControlIntent(manual_input=True)))

    async def send_block_actions(
        self, actions, *, before_send: Callable[[], None] | None = None,
        build_item_use: Callable[[], object] | None = None,
    ) -> int:
        """Submit one or more block actions in a single player input tick."""
        async with self._action_lock:
            await self._ensure_input_origin()
            return await self._send_block_actions_owned(
                actions, before_send=before_send, build_item_use=build_item_use,
            )

    async def _send_block_actions_owned(
        self, actions, *, before_send=None, build_item_use=None,
        submit=None,
    ) -> int:
        submit = self._send_input if submit is None else submit
        item_use = None if build_item_use is None else build_item_use()
        # A prepared START, CONTINUE or STOP is not yet on the wire.
        return await submit(FrameIntent(
            payload=InteractionInput(block_actions=actions, item_use_transaction=item_use),
            manual=ControlIntent(manual_input=True),
            hooks=SubmissionChecks(on_transport_send=None if before_send is None else lambda _: before_send()),
        ))

    def _raise_server_disconnected(self) -> NoReturn:
        detail = self._server_disconnect_error
        if detail is None:
            # Reader-end callbacks run before the reader task records its
            # exception. Resolve that cause once the task has completed.
            read_result = getattr(self.packets, "_reader_end_result", None)
            if read_result is not None:
                ended, detail = read_result()
                if ended:
                    self._server_disconnect_error = detail
        message = str(detail) if detail is not None else ""
        message = message or "server disconnected during movement"
        if isinstance(detail, BaseException):
            raise ConnectionError(message) from detail
        raise ConnectionError(message)

    def _end_session(self, cause=None):
        """Mark the transport terminal and abort any in-flight movement."""
        self._server_disconnected = True
        self._server_disconnect_error = cause
        # A terminal session has no current input pose. Do not let callers
        # mistake the last predicted position for a settled movement result.
        self._positions.suspend()
        self.close()

    async def aclose(self):
        """Stop active movement and drain the input ticker before the transport closes."""
        ticker = self._ticker
        self.close()
        try:
            async with self._action_lock:
                pass
        finally:
            if ticker is not None:
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    def close(self):
        if self._closing:
            return
        self._closing = True
        if self._input_owner is not None:
            self.packets._revoke_player_input(self._input_owner)
        self._prediction_observers.clear()
        if self._dimensions is not None:
            self._dimensions.close()
        if self._on_input_clock_failure is None:
            self._clock.stop()
        self._clear_swimming()
        self._stop_requested = True
        self.route_signals.cancel_edit()
        self.route_signals.notify()
        self._clear_manual_input()
        self._held_controls.clear()
        self._finish_jump()
        self._end_predicted_landing_observation()
        self._predicted_jump_blocks = None
        self._motion.pending_landing = None
        self._vehicles.clear_boat()
        self._vehicles.clear_horse()
        self._reports.server_grounding = None
        self._reports.ground_correction_tick = None
        self._clear_pose_observations()
        self._updated.set()
        if self._ticker is not None:
            self._ticker.cancel()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
