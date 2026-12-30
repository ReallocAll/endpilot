"""Distinguish an accepted server position from the mutable input origin."""

from dataclasses import dataclass
from typing import Literal

from .navigation import Point


PositionSource = Literal[
    "MovePlayer",
    "CorrectPlayerMovePrediction",
    "ServerPlayerPostMovePosition",
    "ChangeDimension",
    "Respawn",
]


@dataclass(frozen=True, slots=True)
class PositionObservation:
    """One accepted server position report for the local player."""

    position: tuple[float, float, float]
    source: PositionSource
    sequence: int


class PositionSync:
    """Accepted reports have a sequence; local prediction never creates a report."""

    __slots__ = (
        "observation",
        "sequence",
        "input_origin",
        "origin_revision",
    )

    def __init__(self) -> None:
        self.observation: PositionObservation | None = None
        self.sequence = 0
        self.input_origin: Point | None = None
        self.origin_revision = 0

    def observe(self, position: Point, source: PositionSource) -> None:
        self.sequence += 1
        self.observation = PositionObservation(position, source, self.sequence)

    def replay(self, position: Point) -> None:
        """Reconstruct a flight frame without advancing the live revision."""
        self.input_origin = position

    def suspend(self) -> None:
        self.input_origin = None

    def set_origin(self, position: Point | None) -> None:
        if position != self.input_origin:
            self.origin_revision += 1
        self.input_origin = position

    def commit_input(self, origin: Point, submitted: Point) -> bool:
        """Only advance the anchor belonging to the submitted frame."""
        if self.input_origin is not origin:
            return False
        self.set_origin(submitted)
        return True

    def clear(self) -> None:
        self.suspend()
        self.observation = None


def packet_point(pos) -> Point:
    return float(pos.x), float(pos.y), float(pos.z)
