"""Ground geometry, correction evidence and calibrated limits shared by route actions."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .navigation_terrain_facts import footprint_cells
from .block_raycast import _UNIT_BOX
from .blocks import Blocks
from .client_clock import TICK_PERIOD_NS
from .navigation import Cell, NavigationPlan, Point
from .simulation import _overlap_times, _PLAYER_HALF_WIDTH, _ICE_RETENTION, _ICE_ACCELERATION, _ICE_REST_SPEED
from .stair_motion import _DOOR_PANEL_THICKNESS

if TYPE_CHECKING:
    from ._navigation_graph import _StandingGraph

_DOOR_PANEL_INSET = _DOOR_PANEL_THICKNESS + _PLAYER_HALF_WIDTH
_SPRINT_FORWARD_THRESHOLD = 0.8
_SPRINT_RESET_TIMEOUT = 4 * TICK_PERIOD_NS / 1e9


@dataclass(slots=True)
class LandingRest:
    """Consecutive neutral frames on the same witnessed landing."""

    anchor: Point | None = None
    frames: int = 0

    def observe(self, position, tolerance=0.):
        if (position is None or self.anchor is None
                or not math.dist(position, self.anchor) <= tolerance):
            self.anchor = position
            self.frames = 0

    def neutral_sent(self, neutral=True):
        if self.anchor is not None:
            self.frames = self.frames + 1 if neutral else 0


_GAP_FORWARD_FRAMES = 12
_GAP_SETTLE_FRAMES = 6
_GAP_MIN_TICKS = _GAP_FORWARD_FRAMES + 3 + _GAP_SETTLE_FRAMES
_STONE_DROP_FORWARD_FRAMES = 9
_STONE_DROP_SETTLE_FRAMES = 6
_STONE_DROP_MIN_TICKS = _STONE_DROP_FORWARD_FRAMES + 6 + _STONE_DROP_SETTLE_FRAMES
_LOWER_SLAB_SETTLE_FRAMES = 6
# The calibrated walk used 35 moving frames, then three to receive the exit correction and one to stop.
_LOWER_SLAB_MIN_TICKS = 35 + 4 + _LOWER_SLAB_SETTLE_FRAMES
_LOWER_SLAB_NEUTRAL_LIMIT = 24
_LADDER_RELEASE_PROGRESS = 1.5
_LADDER_NEUTRAL_FRAMES = 24
_LADDER_SETTLE_FRAMES = 6
_LADDER_SETTLE_DISTANCE = 0.035
_LADDER_DESCENT_PHASE_FRAMES = {"align": 20, "approach": 59, "hold": 37, "exit": 24, "settle": 12}
_LADDER_DESCENT_HOLD_FRAMES = 24
_WATER_PHASE_TICKS = {
    "enter": 36,
    "submerge": 15,
    "stand": 1,
    "prime": 1,
    "start": 12,
    "wall": 34,
    "step_lift": 38,
    "rise": 38,
    "brake": 20,
    "settle": 12,
}
_WATER_MIN_TICKS = 157


_Landing = tuple[int, float, frozenset[tuple[int, int]]]
_PlayerCorrection = tuple[int, bool, tuple[float, float, float], tuple[float, float, float]]


@dataclass(frozen=True, slots=True)
class _OrdinaryAscentLanding:
    cell: Cell
    ground_tick: int
    # Optional correction identity for the existing post-search continuation.
    replan_grounding: _PlayerCorrection | None


def _block_column(x: float, z: float) -> tuple[int, int]:
    return math.floor(x), math.floor(z)


class _LowerSlabDeparture(Exception):
    pass


class _StraightWalkUnsafe(Exception):
    pass


class _PassagePlayerBlocked(_StraightWalkUnsafe):
    pass


class _PassageRunoutBlocked(_PassagePlayerBlocked):
    def __init__(self, delta):
        self.delta = delta


class _WalkInterrupted(Exception):
    def __init__(self, result):
        self.result = result


def _recent_dry_approach(blocks, source, step, plan, pose, position) -> bool:
    """Validate the latest committed level step, not the original stance."""
    if step is None or pose is None:
        return False
    walked_plan, stamp, before, after = step
    if walked_plan is not plan or stamp != pose or after is not position or before[1] != after[1]:
        return False
    x, y, z = before
    nx, _, nz = after
    if not all(blocks.terrain.cruise_stance(cell) for cell in footprint_cells(x, source[1], z, nx - x, nz - z)):
        return False
    feet_y = y - 1.62
    return blocks.terrain.level_walk_clearance((x, feet_y, z), (nx, feet_y, nz)) is True


def _walking_footprint(y: int, x: float, z: float) -> set[Cell]:
    return set(footprint_cells(x, y, z, 0.0, 0.0))


def _walking_segment_cells(y: int, x: float, z: float, dx: float, dz: float) -> Iterator[Cell]:
    def interval(column, start, delta):
        low, high = column - _PLAYER_HALF_WIDTH, column + 1 + _PLAYER_HALF_WIDTH
        a, b = _overlap_times(start, delta, low, high)
        return max(0., a), min(1., b)

    # A column is swept only while both axes overlap it at the same time.
    x_end = x + dx
    for column in range(math.floor(min(x, x_end) - _PLAYER_HALF_WIDTH), math.ceil(max(x, x_end) + _PLAYER_HALF_WIDTH)):
        enter, leave = interval(column, x, dx)
        if enter >= leave:
            continue
        a, b = z + dz * enter, z + dz * leave
        # Limit the candidate rows to this column's swept band. Include one
        # extra row at each end for rounding before the exact interval test.
        row_min = math.floor(min(a, b) - _PLAYER_HALF_WIDTH) - 1
        row_max = math.ceil(max(a, b) + _PLAYER_HALF_WIDTH) + 1
        for row in range(row_min, row_max):
            row_enter, row_leave = interval(row, z, dz)
            if max(enter, row_enter) < min(leave, row_leave):
                yield column, y, row


def _direct_window_exit(window: _StandingGraph, level: int, start, end):
    """Locate the first cardinal center crossing of this window's outer boundary."""
    crossings = []
    for axis, origin in enumerate(window.origin[::2]):
        low, high = origin - window.rules.search_radius, origin + window.rules.search_radius + 1
        if low <= end[axis] < high:
            continue
        direction = 1 if end[axis] >= high else -1
        edge = high if direction > 0 else low
        delta = end[axis] - start[axis]
        if not delta:
            return None
        crossing = (edge - start[axis]) / delta
        crossings.append((crossing, axis, edge, direction))
    if not crossings:
        return None
    fraction, axis, edge, direction = min(crossings)
    if not 0 <= fraction <= 1:
        return None
    across = 1 - axis
    side = start[across] + (end[across] - start[across]) * fraction
    if end[across] != start[across] and abs(side - round(side)) <= 1e-9:
        # A simultaneous turn at the outer corner has no ordered cardinal crossing.
        return None
    point = (edge, side) if axis == 0 else (side, edge)
    inner = edge - 1 if direction > 0 else edge
    row = math.floor(side)
    stance = (inner, level, row) if axis == 0 else (row, level, inner)
    exit_cell = (inner + direction, level, row) if axis == 0 else (row, level, inner + direction)
    if not window.in_bounds(stance):
        return None
    return stance, exit_cell, point


@dataclass(frozen=True, slots=True)
class _DirectWindowHandoff:
    stance: Cell
    next_cell: Cell
    plan: NavigationPlan


@dataclass(frozen=True, slots=True)
class _IdleFallRelease:
    position: Point
    velocity: Point
    pose: tuple
    grounding: _PlayerCorrection
    floor: float
    columns: frozenset[tuple[int, int]]
    # None is a committed ordinary dry landing, rather than a tread runout.
    forward: tuple[int, int] | None
    grounded: bool = False
    revision: int | None = None


@dataclass(slots=True)
class _PredictedDescent:
    """A submitted ledge step and its simulation from an accepted correction."""

    landing: _Landing
    source_column: tuple[int, int]
    blocks: "Blocks"
    dimension: int
    pose: tuple
    correction: _PlayerCorrection | None = None
    position: Point | None = None
    fall_speed: float = 0.0

    @property
    def eye_y(self) -> float:
        return self.landing[1] + 1.62

    @property
    def landed(self) -> bool:
        return self.position is not None and self.position[1] == self.eye_y

    def supports(self, position: Point, *, dx: float = 0.0, dz: float = 0.0) -> bool:
        x, _, z = position
        if not all(map(math.isfinite, (*position, x + dx, z + dz))):
            return False
        level = int(self.landing[1])
        landed = self.landed
        for cell in footprint_cells(x, level, z, dx, dz):
            x, y, z = cell
            if not landed and (x, z) not in self.landing[2]:
                return False
            floor = (x, y - 1, z)
            block = self.blocks.observed_block(floor)
            state = None if block is None else self.blocks._vanilla_state(block.runtime_id)
            if (
                state is None
                or not state.unit_cube
                or state.outline != _UNIT_BOX
                or state.unsafe_support
                or state.unresolved_overhang
                or self.blocks.air(floor, layer=1) is not True
            ):
                return False
            if landed:
                if self.blocks.terrain.flat_stance(cell, allow_vegetation=True) is not True:
                    return False
            elif self.blocks.terrain.descent_landing(cell, runout=True) is not True:
                return False
        return True
