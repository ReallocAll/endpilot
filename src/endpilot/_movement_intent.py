"""Independent, immutable input intents. No live session or prediction state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from collections.abc import Callable

if TYPE_CHECKING:
    from ._movement_wire import InputSubmission
    from ._movement_flight import FlightInput
    from ._movement_types import ForwardInput, _ManualControlUpdate
    from ._route_motion import _PredictedDescent
    from .navigation import Cell, Point
    from .blocks import Blocks
    from .simulation import PlayerSimulationState


@dataclass(frozen=True, slots=True, kw_only=True)
class JumpIntent:
    jump_pressed: bool = False
    jump_edge: bool = True
    water_exit_height: float | None = None
    jump_surface: Callable[[float, float], float | None] | None = None
    landing_target: tuple[float, frozenset[tuple[int, int]]] | None = None
    ascent_takeoff_speed: float | None = None
    descent_blocks: 'Blocks | None' = None
    track_stationary_jump: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ControlIntent:
    control_update: _ManualControlUpdate | None = None
    manual_input: bool = False
    idle_fall: bool = False
    pose_action: str | None = None
    swim_change: bool | None = None
    missed_swing: bool = False
    supplied: ForwardInput | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class InteractionInput:
    item_use_transaction: object = None
    block_actions: object = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class FlightIntent:
    flight: FlightInput | None = None
    flight_switch: bool | None = None
    flight_toggle: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class MotionOverride:
    ordinary_step: PlayerSimulationState | None = None
    collision_motion: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None
    hold_position: bool = False
    tread_fall: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Steering:
    forward: bool = False
    backward: bool = False
    strafe: int = 0
    move_vector: tuple[float, float] | None = None
    sneak_changed: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class GroundConstraints:
    constrain_horizontal: Callable[[Point, Point], tuple[float, float]] | None = None
    walk_height: Callable[[float, float], float] | None = None
    predict_grounded: bool = False
    descent_footing: _PredictedDescent | None = None
    ice_cruise: bool = False
    request_sprint_stop: bool = False
    sprint_stop: tuple[Blocks, tuple[Cell, ...] | None] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SubmissionChecks:
    before_send: Callable[[], None] | None = None
    validate_step: Callable[[tuple[float, float, float], tuple[float, float, float]], None] | None = None
    track_controls: bool = False
    on_transport_send: Callable[[int], None] | InputSubmission | None = None
    before_direction_submit: Callable[[], None] | None = None
    track_ground_release: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class FrameIntent:
    """A complete request for one input slot. No ambient route dictionaries."""

    steering: Steering = Steering()
    ground: GroundConstraints = GroundConstraints()
    jump: JumpIntent = JumpIntent()
    manual: ControlIntent = ControlIntent()
    payload: InteractionInput = InteractionInput()
    air: FlightIntent = FlightIntent()
    override: MotionOverride = MotionOverride()
    hooks: SubmissionChecks = SubmissionChecks()
