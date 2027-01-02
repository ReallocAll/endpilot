"""Movement receipts, controls, and observation value types."""
import asyncio
import math
from dataclasses import dataclass, field, replace
from struct import pack, unpack
from typing import TYPE_CHECKING, Literal


from ._route_motion import (
    _WATER_MIN_TICKS,
    _block_column,
    _Landing,
)
from .blocks import BlockUpdate
from ._terrain_proof import TerrainProof
from .client_clock import TICK_PERIOD_NS
from .navigation import NavigationResult
from .simulation import (
    _PLAYER_HALF_WIDTH,
)

if TYPE_CHECKING:
    from .blocks import Blocks
    from ._movement_position import PositionObservation


@dataclass(slots=True)
class _NavigationMiningEvidence:
    release_unconfirmed: bool = False
    break_receipt: BlockUpdate | None = None

    def observed(self, receipt: BlockUpdate | None):
        self.release_unconfirmed = True
        self.break_receipt = receipt

    def outcome(self, result: NavigationResult) -> NavigationResult:
        if not self.release_unconfirmed:
            return result
        reason = result.reason
        if reason is None and result.status == "unknown":
            reason = "mining_release_unconfirmed"
        return replace(result, reason=reason, mining_release_unconfirmed=True,
                       break_receipt=self.break_receipt)

    def attach(self, error: BaseException) -> None:
        if self.release_unconfirmed:
            error.mining_release_unconfirmed = True
            if self.break_receipt is not None:
                error.break_receipt = self.break_receipt


# The final correction after a stop carries the last friction step (observed
# 5-22 mm); a wider cap than _REST_SPEED settles that snap without accepting a
# walking delta.
_RELEASE_SETTLE_SPEED = 0.025
# A due timer and its waiter can need several turns before the next client tick.
_NAVIGATION_SEARCH_SLICE_NS = TICK_PERIOD_NS // 4
_DROP_PICKUP_RADIUS = 1.2
_WATER_MIN_AIR = _WATER_MIN_TICKS + 30
_ACTOR_FLAGS = 0
_ACTOR_FLAGS_EXTENDED = 92

_Control = Literal["forward", "back", "left", "right", "sprint", "sneak", "jump"]
_DIRECTION_CONTROLS = frozenset({"forward", "back", "left", "right"})
_CONTROLS = _DIRECTION_CONTROLS | {"sprint", "sneak", "jump"}

@dataclass(slots=True)
class _ManualControlUpdate:
    held: set[_Control]
    vector: tuple[float, float] | None
    sneaking: bool
    sprint_key: bool
    release_sprint: bool


def _matches_landing(landing: _Landing, tick: int, pos) -> bool:
    submitted_tick, feet_y, columns = landing
    return (tick >= submitted_tick and abs(float(pos.y) - (feet_y + 1.62)) <= 0.05
            and _block_column(pos.x, pos.z) in columns)


def _finite_rotation(pitch: float, yaw: float) -> tuple[float, float]:
    pitch, yaw = float(pitch), float(yaw)
    if not math.isfinite(pitch) or not math.isfinite(yaw):
        raise ValueError("pitch and yaw must be finite")
    return pitch, yaw


def _look_steps(max_step: tuple[float, float] | None) -> tuple[float, float] | None:
    if max_step is None:
        return None
    try:
        if isinstance(max_step, (str, bytes)):
            raise ValueError
        pitch, yaw = map(float, max_step)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("max_step must contain two positive finite steps") from error
    if not (math.isfinite(pitch) and math.isfinite(yaw) and pitch > 0 and yaw > 0):
        raise ValueError("max_step must contain two positive finite steps")
    return pitch, yaw


def _wire_angle(angle: float) -> float:
    try:
        rounded, = unpack("<f", pack("<f", angle))
    except OverflowError as error:
        raise ValueError("rotation exceeds the protocol angle range") from error
    if not math.isfinite(rounded):
        raise ValueError("rotation exceeds the protocol angle range")
    return rounded


def _wrap_yaw(angle: float) -> float:
    wrapped = math.remainder(angle, 360.0)
    return -180.0 if wrapped == 180.0 else wrapped


def _adjacent_wire_angle(angle: float, direction: float) -> float:
    if angle == 0:
        bits = 1 if direction > 0 else 0x80000001
    else:
        bits, = unpack("<I", pack("<f", angle))
        bits += 1 if (angle > 0) == (direction > 0) else -1
    result, = unpack("<f", pack("<I", bits))
    return result


def _step_wire_angle(start: float, target: float, limit: float, *, axis: Literal["pitch", "yaw"]) -> float:
    current, end = _wire_angle(start), _wire_angle(target)
    wrap = axis == "yaw"
    if wrap:
        current = _wrap_yaw(current)
    delta = _wrap_yaw(_wrap_yaw(end) - current) if wrap else end - current
    if abs(delta) <= limit:
        return target

    direction = math.copysign(1.0, delta)
    bound = current + direction * limit
    rounded = _wire_angle(_wrap_yaw(bound) if wrap else bound)
    candidate = _wrap_yaw(rounded) if wrap else rounded
    advance = _wrap_yaw(candidate - current) if wrap else candidate - current
    if abs(advance) > limit:
        # Nearest float32 rounded past the cap. Use its neighbor toward the start.
        candidate = _adjacent_wire_angle(candidate, -direction)
        if wrap:
            candidate = _wrap_yaw(candidate)
        advance = _wrap_yaw(candidate - current) if wrap else candidate - current
    if not 0 < direction * advance <= limit:
        raise ValueError(f"max_step cannot advance {axis} at protocol precision")
    return candidate


@dataclass(frozen=True, slots=True)
class _LookSubmission:
    waiter: asyncio.Future[int | None]
    target: tuple[float, float]
    max_step: tuple[float, float] | None

    def step(self, rotation: tuple[float, float]) -> tuple[float, float]:
        if self.max_step is None:
            return self.target
        pitch, yaw = rotation
        target_pitch, target_yaw = self.target
        pitch_step, yaw_step = self.max_step
        return (_step_wire_angle(pitch, target_pitch, pitch_step, axis="pitch"),
                _step_wire_angle(yaw, target_yaw, yaw_step, axis="yaw"))


def _prediction_terrain_known(blocks: "Blocks", position: tuple[float, float, float]) -> bool:
    if not all(map(math.isfinite, position)):
        return False
    x, y, z = position
    # Use the ordinary input's standing volume and the block just below its feet.
    feet = y - 1.62
    return all(
        blocks.air((i, j, k), layer=layer) is not None
        for i in range(math.floor(x - _PLAYER_HALF_WIDTH), math.ceil(x + _PLAYER_HALF_WIDTH))
        for k in range(math.floor(z - _PLAYER_HALF_WIDTH), math.ceil(z + _PLAYER_HALF_WIDTH))
        for j in range(math.floor(feet + 0.001) - 1, math.ceil(feet + 1.8))
        for layer in (0, 1)
    )


@dataclass(frozen=True, slots=True)
class PredictionStep:
    """One submitted and fully committed ordinary local movement prediction."""

    input_tick: int
    position: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class BlockApproach:
    """Outcome based on observed terrain and the latest predicted stance.

    The frame count records submitted moving input. The feet block and Bedrock face are
    present on arrival. Server position and interaction acceptance are separate
    observations.
    """

    status: Literal["reached", "unobserved", "unreachable", "stopped", "budget_exhausted", "range_limited", "rejected"]
    frames: int
    stand_position: tuple[int, int, int] | None = None
    face: int | None = None
    source: Literal["navigation", "current_stance"] = field(default="navigation", kw_only=True)
    navigation_result: NavigationResult | None = field(default=None, kw_only=True, compare=False)

    @classmethod
    def from_route(cls, route: NavigationResult, face: int | None):
        status = {"unknown": "unobserved", "budget": "budget_exhausted"}.get(route.status, route.status)
        if status == "reached" and not route.arrived:
            return cls("unobserved", route.frames, navigation_result=route)
        return cls(status, route.frames, route.stand_position, face, navigation_result=route)


class _IdleFallStale(Exception):
    """A checked idle frame ceased to be current before transport submission."""


@dataclass(frozen=True, slots=True)
class ForwardInput:
    """Facing in degrees and forward distance in blocks for one flat-ground frame."""

    yaw: float
    distance: float

    def __post_init__(self):
        if not math.isfinite(self.yaw) or not math.isfinite(self.distance) or self.distance < 0:
            raise ValueError("forward input requires a finite yaw and a finite nonnegative distance")


def _fresh_walk_correction(observation, position, plan_sequence, seen_cells, cell, *, remaining, expired, stopped):
    """A current accepted own correction may invalidate one ordinary walk plan."""
    return (remaining > 0 and not (expired or stopped)
            and observation is not None
            and observation.source == "CorrectPlayerMovePrediction"
            and observation.sequence > plan_sequence
            and observation.position is position
            and cell not in seen_cells)


@dataclass(frozen=True, slots=True)
class MovementState:
    """Predicted feet position and velocity in blocks per client tick.

    Ground describes server observations, with an unknown state after an
    ungrounded teleport until the next travel observation. Corrections count
    every received local-player correction. Moving also covers a ground release
    whose remaining motion cannot be predicted until the server reports a stop,
    and a pending landing without a sufficiently recent ground correction.
    Sprint and sneak describe submitted inputs. Glide and crawl reflect
    local-player metadata, with None until observed. Predicted support contact
    is local evidence only and never changes ground.
    """

    feet_position: tuple[float, float, float] | None
    velocity: tuple[float, float, float]
    on_ground: bool | None
    correction_count: int
    moving: bool
    sprint_key_down: bool
    sprinting: bool
    sneaking: bool
    gliding: bool | None = None
    crawling: bool | None = None
    predicted_support_contact: bool | None = None
    # The last accepted server report is independent of predicted feet.
    # Preserve value comparison for callers using MovementState as motion output.
    position_observation: "PositionObservation | None" = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class StanceSnapshot:
    """Movement and dry support observed together while reading the current client.

    The accepted position report remains on movement.position_observation.
    Supported feet are local input evidence and do not change reported ground.
    Interaction ownership is independent of support and readiness to act.
    """

    movement: MovementState
    supported_feet: tuple[float, float, float] | None
    interaction_idle: bool
    health: float | None
    rotation: tuple[float, float] | None = None
    navigation_origin_feet: tuple[float, float, float] | None = None


@dataclass(slots=True)
class _PoseIntent:
    enabled: bool
    awaiting_opposite: bool
    confirmed: bool = False

    def observe(self, value: bool | None) -> None:
        if not self.confirmed:
            if value is not self.enabled:
                self.awaiting_opposite = False
            elif not self.awaiting_opposite:
                self.confirmed = True


class _FollowTargetLost(Exception):
    pass


class _RouteGoalMoved(Exception):
    """The bound target is still live, but its previous route no longer matches."""


class _NavigationGroundSpeedLost(Exception):
    pass


@dataclass(slots=True)
class _NavigationGroundSpeed:
    blocks: "Blocks"
    stance: tuple
    tick: int
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class PredictedLanding:
    """A locally predicted landing after its input frame was submitted."""

    jump_tick: int
    landing_tick: int
    feet_position: tuple[float, float, float]


@dataclass(slots=True)
class _PredictedJump:
    tick: int
    launch: tuple[float, float, float]
    swept_to: tuple[float, float, float]
    terrain: TerrainProof

    @classmethod
    def prove(cls, blocks, tick, launch, end):
        terrain = blocks.terrain_proof(lambda: blocks.terrain.stationary_jump_terrain(launch, end))
        if terrain.current:
            return cls(tick, launch, end, terrain)
        return None
