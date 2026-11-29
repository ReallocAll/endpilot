"""Coordinates for block cells and Bedrock's 16-block sections."""

from collections.abc import Sequence
from dataclasses import dataclass
from math import floor, isfinite


@dataclass(frozen=True, slots=True)
class BlockLocation:
    """An integer world block and its addresses within the terrain grid."""

    position: tuple[int, int, int]

    def __post_init__(self):
        position = tuple(self.position)
        if len(position) != 3 or any(type(axis) is not int for axis in position):
            raise ValueError("position must contain three integer block coordinates")
        object.__setattr__(self, "position", position)

    @property
    def column(self) -> tuple[int, int]:
        x, _, z = self.position
        return x >> 4, z >> 4

    @property
    def section_y(self) -> int:
        return self.position[1] >> 4

    @property
    def section_origin(self) -> tuple[int, int, int]:
        cx, cz = self.column
        return cx << 4, self.section_y << 4, cz << 4

    @property
    def local(self) -> tuple[int, int, int]:
        x, y, z = self.position
        return x & 15, y & 15, z & 15

    @property
    def storage_index(self) -> int:
        x, y, z = self.local
        return (x << 8) | (z << 4) | y


def locate_block(position: Sequence[int | float]) -> BlockLocation:
    """Floor three finite world coordinates and return their block location."""
    invalid = "position must contain three finite int or float world coordinates"
    if not isinstance(position, Sequence) or isinstance(position, (str, bytes, bytearray, memoryview)):
        raise ValueError(invalid)
    if len(position) != 3 or any(
        type(axis) not in (int, float) or (type(axis) is float and not isfinite(axis)) for axis in position
    ):
        raise ValueError(invalid)
    x, y, z = position
    return BlockLocation((floor(x), floor(y), floor(z)))
