"""Observed water columns and the bank geometry required by each crossing."""

from dataclasses import dataclass

from .block_data import _SOURCE_WATER_HASH
from .block_view import _terrain_verdict

_UNSTABLE_WATER_FOOTING = ("minecraft:ice", "minecraft:packed_ice", "minecraft:blue_ice",
                          "minecraft:frosted_ice", "minecraft:slime")


@dataclass(frozen=True, slots=True)
class _WadingShore:
    depths: tuple[int, ...]
    deep: int | None
    shoal: int
    length: int = 2


@dataclass(frozen=True, slots=True)
class _RoofedWaterShore:
    depth: int
    headroom: int


@dataclass(frozen=True, slots=True)
class _OpenWaterShore:
    length: int
    backstop: bool
    shallow_entry: bool


_WaterShore = _OpenWaterShore | _RoofedWaterShore | _WadingShore


class WaterTerrain:
    """Water reads share Terrain's block view and stance clearance checks."""

    def still_water(self, position: tuple[int, int, int]) -> bool | None:
        block = self.world.observed_block(position)
        extra = self.world.air(position, layer=1)
        if extra is False or (block is not None and block.is_air is not None
                              and block.runtime_id != _SOURCE_WATER_HASH):
            return False
        return True if block is not None and block.runtime_id == _SOURCE_WATER_HASH and extra is True else None

    def water_surface_extent(self, source, dx, dz, limit):
        x, y, z = source
        first = 1
        surface = self.still_water((x + dx, y - 1, z + dz))
        if surface is False:
            first = 2
            surface = self.still_water((x + 2 * dx, y - 1, z + 2 * dz))
        if surface is not True:
            return None
        for n in range(first + 1, limit + 1):
            surface = self.still_water((x + n * dx, y - 1, z + n * dz))
            if surface is not True:
                return n if surface is False else -1
        return -1

    def wading_water_crossing(
        self, source, dx, dz, stride, *, stop_at_unknown_surface=False,
    ) -> _WadingShore | bool | None:
        if (not self.world.hashed_runtime_ids or self.world._protocol not in (2225, 2259)
                or self.world._protocol == 2259 and not self.world._can_read_block_state()):
            return False
        x, y, z = source

        def at(n, height):
            return x + n * dx, height, z + n * dz

        def dry(n):
            return (self.world._dry_full_support(at(n, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                    self.stance_clearance(at(n, y)), self.stance_clearance(at(n, y + 1)))

        first = self.still_water(at(1, y - 1))
        entry = 2 if first is False else 1
        if entry == 2:
            first = self.still_water(at(2, y - 1))
            if first is False:
                return False
        checks = [ok for n in range(entry) for ok in dry(n)]
        depths = [0] * entry
        for n in range(entry, stride):
            surface = first if n == entry else self.still_water(at(n, y - 1))
            if surface is False:
                return False
            if surface is None and stop_at_unknown_surface:
                return None
            checks.append(surface)
            depth = 1
            for level in (y - 2, y - 3):
                water = self.still_water(at(n, level))
                if water is True:
                    depth += 1
                else:
                    checks.append(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                                  if water is False else None)
                    break
            depths.append(depth)
            checks.extend(self.stance_clearance(at(n, level)) for level in range(y, y + 3))
        checks.extend(dry(stride))
        checks.extend(dry(stride + 1))
        checks.extend(self.stance_clearance(at(n, y + 2)) for n in (stride, stride + 1))
        if (verdict := _terrain_verdict(checks)) is not True:
            return verdict
        if all(d == 1 for d in depths[entry:]):
            return _WadingShore(tuple(depths), None, entry)
        if depths[-1] != 1 or 3 not in depths:
            return False
        deep, last_deep = depths.index(3), len(depths) - 1 - depths[::-1].index(3)
        shoal = last_deep + 1
        if (any(d != 3 for d in depths[deep:shoal])
                or any(b < a for a, b in zip(depths[:deep], depths[1:deep]))
                or any(a - b not in (0, 1) for a, b in zip(depths[shoal - 1:], depths[shoal:]))):
            return False
        return _WadingShore(tuple(depths), deep, shoal)

    def roofed_water_crossing(self, source, dx, dz, stride) -> _RoofedWaterShore | bool | None:
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids or stride != 4:
            return False
        x, y, z = source
        depth, headroom = 4, 2

        def at(column, level):
            return x + column * dx, level, z + column * dz

        # The backed banks and roof enclose the centered sweep. Neighbouring
        # shapes outside its width need no inferred collision data.
        checks = [self.stance_clearance(at(n, level)) for n in range(stride + 1)
                  for level in range(y, y + headroom)]
        checks.extend(self.world._dry_full_support(at(n, y + headroom)) for n in range(stride + 1))
        checks.extend(self.still_water(at(n, level)) for n in range(1, stride)
                      for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                      for n in (0, stride) for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(stride + 1, level))
                      for level in range(y, y + headroom))
        if False in checks:
            return False
        return _RoofedWaterShore(depth, headroom) if all(checks) else None

    def still_water_crossing(
        self, source: tuple[int, int, int], dx: int, dz: int, stride: int,
    ) -> _OpenWaterShore | bool | None:
        """Return the dry length, a solid step at its end, and a shallow entry."""
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids:
            return False
        x, y, z = source

        def at(column, level):
            return x + column * dx, level, z + column * dz

        first = self.still_water(at(2, y - 1))
        if first is False:
            return False
        entry_floor = at(2, y - 3)
        entry_water = self.still_water(entry_floor)
        shallow_entry = entry_water is False
        required = [first, self.world._dry_full_support(entry_floor) if shallow_entry else entry_water]
        # A centered lane contains the full player width. The entry may be
        # shallower before the player submerges, and only the swept depth matters.
        for column in range(2, stride):
            if column == 2:
                required.append(self.still_water(at(column, y - 2)))
            else:
                required.extend(self.still_water(at(column, level)) for level in range(y - 3, y))
            required.extend(self.stance_clearance(at(column, level)) for level in range(y, y + 3))
        def dry_column(column):
            checks = (self.world._dry_full_support(at(column, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                      *(self.stance_clearance(at(column, level)) for level in range(y, y + 3)))
            return _terrain_verdict(checks)

        required.extend(dry_column(column) for column in (0, 1, stride))
        for column in (1, stride):
            required.extend(self.world._dry_full_support(at(column, level)) for level in range(y - 3, y - 1))
        if (verdict := _terrain_verdict(required)) is not True:
            return verdict

        # An observed full step contains the landing on a short bank. An
        # open bank needs enough supported ground for the airborne coast.
        for length in range(1, 5):
            column = stride + length
            dry = dry_column(column)
            if dry is True:
                continue
            if length >= 3:
                return _OpenWaterShore(length, False, shallow_entry)
            step = (
                self.world._dry_full_support(at(column, y), excluded=_UNSTABLE_WATER_FOOTING),
                self.world._dry_full_support(at(column, y - 1)),
                self.stance_clearance(at(column, y + 1)),
                self.stance_clearance(at(column, y + 2)),
            )
            if all(step):
                return _OpenWaterShore(length, True, shallow_entry)
            return False if dry is False and False in step else None
        return _OpenWaterShore(5, False, shallow_entry)
