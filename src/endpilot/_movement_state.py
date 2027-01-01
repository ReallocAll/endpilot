"""Separate packet evidence from committed prediction and pending control obligations.

The connection owns both stores for its lifetime. Route policies borrow read-only
views and must re-read after awaiting. A historical ground bit or correction
velocity alone cannot establish a local contact or an active fall.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .simulation import _REST_SPEED
from ._movement_prediction import JumpProjection

if TYPE_CHECKING:
    from ._movement_position import PositionObservation
    from ._movement_types import _PredictedJump
    from ._route_motion import _Landing, _PlayerCorrection, _PredictedDescent
    from .navigation import Point


def _ground_release_confirmed(grounding: _PlayerCorrection, release_tick: int) -> bool:
    tick, on_ground, _, (vx, _, vz) = grounding
    return tick >= release_tick and on_ground and abs(vx) < _REST_SPEED and abs(vz) < _REST_SPEED


@dataclass(slots=True)
class GroundMoveReport:
    """One accepted ordinary ground packet; a landing is a stricter use of it."""

    tick: int
    sequence: int
    observation: PositionObservation
    grounding: _PlayerCorrection | None
    fall_landing: bool

    def after(self, tick: int, *, require_tick=False) -> bool:
        return not require_tick if self.tick == 0 else self.tick > tick


@dataclass(slots=True)
class ServerReports:
    external_motion_position_sequence: int | None = None
    unsettled_impulse_tick: int | None = None
    ground_correction_tick: int | None = None
    server_grounding: _PlayerCorrection | None = None
    ground_move: GroundMoveReport | None = None
    travel_reports: int = 0
    jump_descent_correction: _PlayerCorrection | None = None
    observed_ground: bool | None = None
    pose_generation: int = 0
    prediction_pose_revision: int = 0
    correction_count: int = 0
    last_correction_tick: int = -1
    teleport_pending: int | None = None

    def impulse(self, sequence, tick):
        # The input clock, not the actor packet's server tick, bounds later corrections.
        self.external_motion_position_sequence = sequence
        self.unsettled_impulse_tick = tick

    def correct(self, tick, on_ground, position, velocity):
        self.server_grounding = (tick, on_ground, position, velocity)
        self.observed_ground = on_ground
        self.last_correction_tick = tick
        if (self.unsettled_impulse_tick is not None and tick >= self.unsettled_impulse_tick
                and on_ground and not any(velocity)):
            self.unsettled_impulse_tick = None

    def discard_move_landing(self) -> None:
        if self.ground_move is not None:
            self.ground_move.fall_landing = False


    def reset_grounding(self, last_tick: int) -> None:
        self.last_correction_tick = last_tick
        self.server_grounding = None
        self.ground_correction_tick = None
        self.observed_ground = None

    def invalidate_pose(self) -> None:
        self.pose_generation += 1
        self.ground_move = None
        self.jump_descent_correction = None


@dataclass(frozen=True, slots=True)
class _PredictedRelease:
    tick: int
    generation: int


@dataclass(frozen=True, slots=True)
class _ReleaseDebt:
    tick: int
    accepts_near_rest: bool


@dataclass(slots=True)
class LocalMotion:
    # A stopped prediction on a server-witnessed bed. Never a position report.
    shallow_rest: tuple[int, int, int] | None = None
    velocity: Point = (0.0, 0.0, 0.0)
    fall_velocity: float | None = None
    predicted_descent: _PredictedDescent | None = None
    pending_landing: _Landing | None = None
    landing_candidate: _Landing | None = None
    predicted_jump: _PredictedJump | None = None
    jump: JumpProjection = JumpProjection()
    jump_was_pressed: bool = False
    jump_release_clock_tick: int | None = None
    _release: _PredictedRelease | _ReleaseDebt | None = None

    @property
    def unconfirmed_ground_release_tick(self) -> int | None:
        release = self._release
        return release.tick if isinstance(release, _ReleaseDebt) else None

    @property
    def has_release_prediction(self) -> bool:
        return isinstance(self._release, _PredictedRelease)

    def accept_correction(self, velocity: Point, *, on_ground: bool) -> None:
        self.velocity = velocity
        self.fall_velocity = velocity[1] if not on_ground and velocity[1] < 0 else None

    def reset_velocity(self) -> None:
        self.velocity = (0., 0., 0.)

    def rebase(self, positions, origin: Point, velocity: Point, *, replay=False) -> None:
        # Flight reconstruction is an accepted local replay, not a report.
        if replay:
            positions.replay(origin)
        else:
            positions.set_origin(origin)
        self.velocity = velocity

    def commit_input(self, positions, reports, origin, submitted, velocity, *, correction_tick) -> bool:
        if not positions.commit_input(origin, submitted):
            return False
        if submitted != origin:
            reports.discard_move_landing()
        if reports.last_correction_tick == correction_tick:
            self.velocity = velocity
        return True

    def retire_release_prediction(self) -> None:
        if self.has_release_prediction:
            self._release = None

    def reset_ground_release(self) -> None:
        self._release = None

    def require_ground_release(self, tick: int, *, unpredicted=False) -> None:
        """A newer neutral can never relax the earlier release's evidence requirement."""
        release = self._release
        if release is not None and release.tick <= tick:
            accepts_near_rest = (isinstance(release, _ReleaseDebt) and release.accepts_near_rest
                                 or release.tick == tick and unpredicted)
            tick = release.tick
        else:
            accepts_near_rest = unpredicted
        self._release = _ReleaseDebt(tick, accepts_near_rest)

    def record_ground_release(self, tick: int, generation: int) -> None:
        if self._release is None:
            self._release = _PredictedRelease(tick, generation)

    def observe_ground_release(self, grounding: _PlayerCorrection, generation: int) -> None:
        from ._movement_types import _RELEASE_SETTLE_SPEED

        release = self._release
        if release is None:
            return
        tick, grounded, _, (vx, _, vz) = grounding
        if tick < release.tick:
            return
        near_rest = grounded and abs(vx) < _RELEASE_SETTLE_SPEED and abs(vz) < _RELEASE_SETTLE_SPEED
        proven = _ground_release_confirmed(grounding, release.tick)
        if isinstance(release, _ReleaseDebt):
            if proven or release.accepts_near_rest and near_rest:
                self._release = None
        elif release.generation == generation:
            self._release = None if proven or near_rest else _ReleaseDebt(release.tick, False)

    def confirm_held_release(self, grounding, position, next_tick: int) -> bool:
        """A prior grounded report plus an actually submitted stationary hold."""
        from ._movement_types import _RELEASE_SETTLE_SPEED

        debt = self.unconfirmed_ground_release_tick
        if debt is None:
            return True
        if (grounding is None or not grounding[1] or grounding[2] != position
                or abs(grounding[3][0]) >= _RELEASE_SETTLE_SPEED
                or abs(grounding[3][2]) >= _RELEASE_SETTLE_SPEED
                or self.pending_landing is not None or self.jump.floor is not None
                or grounding[0] >= debt or next_tick <= debt):
            return False
        self.reset_ground_release()
        return True
