"""Pure, bounded local prediction for ordinary movement on dry flat ground."""

from dataclasses import dataclass, field
from itertools import product
import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .blocks import Blocks


_GROUND_FRICTION = 0.546
_GROUND_ACCELERATION = 0.16277136 / _GROUND_FRICTION**3
_REST_SPEED = 0.003
_PLAYER_HALF_WIDTH = 0.30
_JUMP_TAKEOFF_SPEED = 0.42
_JUMP_GRAVITY = 0.08
_JUMP_VERTICAL_DRAG = 0.98


def _manual_acceleration(speed: float, grounded: bool, sprinting: bool) -> float:
    return speed * _GROUND_ACCELERATION if grounded else 0.026 if sprinting else 0.02


def _horizontal_delta(strafe: float, forward: float, yaw: float, step: float, scale: float) -> tuple[float, float]:
    # Normalize full-strength diagonal motion without changing the raw inputs.
    step /= max(1.0, math.hypot(scale * strafe, scale * forward))
    return (step * (strafe * math.cos(yaw) - forward * math.sin(yaw)),
            step * (forward * math.cos(yaw) + strafe * math.sin(yaw)))


def _horizontal_velocity(dx: float, dz: float, grounded: bool) -> tuple[float, float]:
    drag = _GROUND_FRICTION if grounded else 0.91
    vx, vz = dx * drag, dz * drag
    return (0.0 if abs(vx) < _REST_SPEED else vx, 0.0 if abs(vz) < _REST_SPEED else vz)


def _jump_step(
    y: float, floor_y: float, rise: float, *,
    gravity: float = _JUMP_GRAVITY, vertical_drag: float = _JUMP_VERTICAL_DRAG,
) -> tuple[float, float]:
    return max(floor_y, y + rise), (rise - gravity) * vertical_drag


@dataclass(frozen=True, slots=True)
class PlayerSimulationControls:
    """One frame of local strafe and forward axes, each from -1 to 1, and a jump key.

    Positive axes move left and forward relative to the captured yaw.
    """

    strafe: float = 0.0
    forward: float = 0.0
    jump: bool = False

    def __post_init__(self):
        if not (-1 <= self.strafe <= 1 and -1 <= self.forward <= 1):
            raise ValueError("simulation axes must be finite and within [-1, 1]")
        if not isinstance(self.jump, bool):
            raise TypeError("simulation jump must be boolean")


@dataclass(frozen=True, slots=True)
class _FlatTerrain:
    floor_y: int
    half_width: float
    height: float
    support: frozenset[tuple[int, int]]
    air: frozenset[tuple[int, int, int]]

    def covers(self, start: tuple[float, float, float], end: tuple[float, float, float]) -> bool:
        x, y, z = start
        nx, ny, nz = end
        columns = product(range(math.floor(min(x, nx) - self.half_width),
                                math.ceil(max(x, nx) + self.half_width)),
                          range(math.floor(min(z, nz) - self.half_width),
                                math.ceil(max(z, nz) + self.half_width)))
        heights = range(math.floor(min(y, ny)), math.ceil(max(y, ny) + self.height))
        return all((sx, sz) in self.support and all((sx, sy, sz) in self.air for sy in heights)
                   for sx, sz in columns)


@dataclass(frozen=True, slots=True)
class PlayerSimulationState:
    """A forkable flat-ground prediction snapshot from Bot.capture_simulation_state.

    Feet position is in blocks. Velocity is the carried motion for the next
    step in blocks per tick. Yaw is in Bedrock degrees and stays fixed.
    """

    feet_position: tuple[float, float, float]
    velocity: tuple[float, float, float]
    on_ground: bool
    yaw: float
    _terrain: _FlatTerrain = field(repr=False)


def _capture_flat_terrain(
    blocks: "Blocks", feet: tuple[float, float, float], body_size: tuple[float, float],
) -> _FlatTerrain:
    x, y, z = feet
    cx, floor_y, cz = math.floor(x), round(y), math.floor(z)
    support = set()
    air = set()
    for sx, sz in product(range(cx - 1, cx + 2), range(cz - 1, cz + 2)):
        floor = (sx, floor_y - 1, sz)
        block = blocks.observed_block(floor)
        state = None if block is None else blocks._vanilla_state(block.runtime_id)
        # These full-height surfaces have calibrated ordinary ground friction.
        if (state is not None and state.name in ("minecraft:stone", "minecraft:grass_block")
                and state.unit_cube and not state.unsafe_support
                and blocks._stance_air(blocks.observed_block(floor, layer=1)) is True):
            support.add((sx, sz))
        for sy in range(floor_y, floor_y + 4):
            cell = (sx, sy, sz)
            if all(blocks._stance_air(blocks.observed_block(cell, layer=layer)) is True for layer in (0, 1)):
                air.add(cell)
    width, height = body_size
    return _FlatTerrain(floor_y, max(_PLAYER_HALF_WIDTH, width / 2), max(1.8, height),
                        frozenset(support), frozenset(air))


def simulate_player_step(
    state: PlayerSimulationState, controls: PlayerSimulationControls, *,
    gravity: float = _JUMP_GRAVITY, vertical_drag: float = _JUMP_VERTICAL_DRAG,
) -> PlayerSimulationState | None:
    """Predict one input tick using only the immutable snapshot and controls.

    After applying this tick's vertical displacement, subtract ``gravity`` in
    blocks per tick squared and multiply by ``vertical_drag`` to obtain the
    next tick's vertical speed. Both parameters must be finite. Gravity zero
    adds no downward acceleration. A multiplier of one applies no damping.
    The parameters apply to this step only.

    Return None if the swept footprint or body leaves confirmed flat, dry
    terrain or the result is not finite. Branches can reuse any earlier state,
    including after disconnect.
    """
    if not isinstance(state, PlayerSimulationState) or not isinstance(controls, PlayerSimulationControls):
        raise TypeError("expected PlayerSimulationState and PlayerSimulationControls")
    if not math.isfinite(gravity) or not math.isfinite(vertical_drag):
        raise ValueError("gravity and vertical_drag must be finite")
    x, y, z = state.feet_position
    vx, rise, vz = state.velocity
    acceleration = _manual_acceleration(0.1, state.on_ground, False)
    dx, dz = _horizontal_delta(controls.strafe, controls.forward, math.radians(state.yaw), acceleration, 1.0)
    dx += vx
    dz += vz
    vx, vz = _horizontal_velocity(dx, dz, state.on_ground)
    floor_y = state._terrain.floor_y
    if state.on_ground and controls.jump:
        rise = _JUMP_TAKEOFF_SPEED
    y_next, rise_next = _jump_step(y, floor_y, rise, gravity=gravity, vertical_drag=vertical_drag)
    on_ground = y_next == floor_y
    if not math.isfinite(y_next) or (not on_ground and not math.isfinite(rise_next)):
        return None
    end = (x + dx, y_next, z + dz)
    if not state._terrain.covers(state.feet_position, end):
        return None
    velocity = (vx, 0.0 if on_ground else rise_next, vz)
    return PlayerSimulationState(end, velocity, on_ground, state.yaw, state._terrain)
