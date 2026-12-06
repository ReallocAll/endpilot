"""Retain real observations separately from revocable predictions."""

from collections import deque
from dataclasses import dataclass, replace
from math import isfinite
from typing import Literal

from .simulation import (
    _POSE_TOLERANCE, _Terrain, _collision_pose, _feet_support,
    PlayerSimulationControls, PlayerSimulationState, simulate_player_step,
)

type _Point = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class _PoseEvidence:
    feet: _Point
    velocity: _Point | None
    grounded: bool | None
    input_tick: int | None


@dataclass(frozen=True, slots=True)
class _ProposedInput:
    tick: int
    controls: PlayerSimulationControls
    predicted: PlayerSimulationState


class _OrdinaryMotion:
    """One epoch's raw observations and revocable dry prediction.

    The caller must close this owner on a session/pose reset. On a relevant
    terrain or movement-mode change, call invalidate_prediction; there is
    no optimistic rebasing onto a newer world. An instance never sends input.
    """

    def __init__(self, evidence: _PoseEvidence, captured: PlayerSimulationState, *, history_size: int):
        if history_size < 0 or not self._valid_evidence(evidence):
            raise ValueError("invalid motion anchor")
        if (not evidence.grounded or any(abs(a - b) > _POSE_TOLERANCE for a, b in zip(captured.feet_position, evidence.feet, strict=True))
                or (evidence.velocity is not None and captured.velocity != evidence.velocity) or not captured.on_ground):
            raise ValueError("capture and observation disagree")
        self._observation = evidence
        self._last_correction = evidence.input_tick or 0
        self._prediction: PlayerSimulationState | None = captured
        self._committed: deque[_ProposedInput] = deque(maxlen=history_size)
        self._prepared: _ProposedInput | None = None
        self._last_submitted = self._last_correction

    @property
    def observation(self) -> _PoseEvidence:
        return self._observation

    @property
    def prediction(self) -> PlayerSimulationState | None:
        return self._prediction

    def committed_controls(self, after: int, through: int) -> tuple[PlayerSimulationControls, ...]:
        return tuple(frame.controls for frame in self._committed if after < frame.tick <= through)

    def invalidate_prediction(self) -> None:
        self._prediction = self._prepared = None
        self._committed.clear()

    def prepare(self, tick: int, controls: PlayerSimulationControls, *, terrain: _Terrain | None = None) -> _ProposedInput | None:
        if (self._prepared is not None or self._prediction is None
                or tick <= self._last_submitted or controls.jump):
            return None
        baseline = self._prediction if terrain is None else replace(self._prediction, _terrain=terrain)
        predicted = simulate_player_step(baseline, controls)
        if predicted is None or not predicted.on_ground:
            return None
        proposal = _ProposedInput(tick, controls, predicted)
        self._prepared = proposal
        return proposal

    def commit(self, proposal: _ProposedInput) -> bool:
        """Advance only the proposal still current after transport succeeds."""
        if proposal is not self._prepared:
            return False
        self._last_submitted = proposal.tick
        self._prediction = proposal.predicted
        self._committed.append(proposal)
        self._prepared = None
        return True

    def abort(self, proposal: _ProposedInput, *, delivery_uncertain: bool) -> None:
        if proposal is self._prepared:
            if delivery_uncertain:
                self.invalidate_prediction()
            else:
                self._prepared = None

    @staticmethod
    def _valid_evidence(evidence: _PoseEvidence) -> bool:
        return (all(map(isfinite, evidence.feet))
                and (evidence.velocity is None or all(map(isfinite, evidence.velocity)))
                and (evidence.input_tick is None or evidence.input_tick >= 0))

    def correct(self, evidence: _PoseEvidence) -> Literal["ignored", "unknown", "predicted"]:
        if not self._valid_evidence(evidence):
            return "ignored"
        tick = evidence.input_tick or 0
        if tick and tick <= self._last_correction:
            return "ignored"
        self._observation = evidence
        if tick:
            self._last_correction = tick
        # In-flight transport may already have accepted our proposal. Its late
        # return cannot install a pose based on the previous observation.
        if self._prepared is not None or not tick or evidence.velocity is None or not evidence.grounded:
            self.invalidate_prediction()
            return "unknown"
        frames = tuple(self._committed)
        index = next((i for i, frame in enumerate(frames) if frame.tick == tick), None)
        if index is None or any(b.tick != a.tick + 1 for a, b in zip(frames[index:], frames[index + 1:])):
            self.invalidate_prediction()
            return "unknown"
        before = frames[index].predicted
        # A confirmed footpoint must have independently measured support in
        # the retained terrain before it becomes a simulation anchor.
        terrain = before._terrain
        feet = _collision_pose(terrain, evidence.feet)
        if feet is None or any(abs(a - b) > _POSE_TOLERANCE for a, b in zip(feet, evidence.feet, strict=True)):
            self.invalidate_prediction()
            return "unknown"
        body = terrain.body(feet)
        boxes = terrain.boxes(body)
        if not isinstance(boxes, tuple) or not isinstance(_feet_support(body, boxes, _POSE_TOLERANCE), float):
            self.invalidate_prediction()
            return "unknown"
        state = replace(before, feet_position=feet, velocity=evidence.velocity, on_ground=True)
        replay = [_ProposedInput(tick, frames[index].controls, state)]
        for frame in frames[index + 1:]:
            # Reuse each submitted frame's geometry, not the original anchor's five-cell window.
            basis = replace(state, _terrain=frame.predicted._terrain)
            step = simulate_player_step(basis, frame.controls)
            if step is None or not step.on_ground:
                self.invalidate_prediction()
                return "unknown"
            state = step
            replay.append(_ProposedInput(frame.tick, frame.controls, state))
        self._committed.clear()
        self._committed.extend(replay)
        self._prediction = state
        return "predicted"
