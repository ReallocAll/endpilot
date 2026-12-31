"""Policy-free observed terrain facts; no reachability or motion authorization."""

from functools import cache
from math import floor, isfinite

from .block_raycast import _UNIT_BOX
from .simulation import _PLAYER_HALF_WIDTH

UNIT_CUBE = (_UNIT_BOX,)


_FALLING_BLOCKS = frozenset({
    "minecraft:sand", "minecraft:red_sand", "minecraft:gravel",
    "minecraft:anvil", "minecraft:chipped_anvil", "minecraft:damaged_anvil", "minecraft:dragon_egg",
    "minecraft:suspicious_sand", "minecraft:suspicious_gravel",
})


def is_falling_block(name: str | None) -> bool:
    """Identify gravity blocks by vanilla name. A missing name does not prove clearance."""
    return name in _FALLING_BLOCKS or (name is not None and name.endswith("_concrete_powder"))


class TerrainFacts:
    """Memoize only a synchronous read phase; discard before awaiting or acting."""

    def __init__(self, terrain):
        self.observed_block = cache(terrain.observed_block)
        self.observed_block_name = cache(terrain.observed_block_name)
        self.observed_block_collision_boxes = cache(terrain.observed_block_collision_boxes)


def air_state(terrain, cell, layer=0):
    block = terrain.observed_block(cell, layer=layer)
    return None if block is None else block.is_air


def is_air(terrain, cell, layer=0):
    return air_state(terrain,cell,layer) is True


def dry_air(terrain, cell):
    """Strict primary empty, then known-empty auxiliary layer."""
    primary=air_state(terrain,cell)
    return air_state(terrain,cell,1) if primary is True else primary


def is_dry_air(terrain, cell):
    return dry_air(terrain,cell) is True


def dry_cube(terrain, cell):
    return is_air(terrain,cell,1) and terrain.observed_block_collision_boxes(cell)==UNIT_CUBE


def dry_stand(terrain, cell, *, allow_non_solid=False):
    """Full cube and two dry body cells. Optional clearance admits empty shapes.

    Collision-free cells can still be hazardous. No route or safety is implied.
    """
    x, y, z = cell
    if not dry_cube(terrain, (x, y - 1, z)):
        return False
    for body in (cell, (x, y + 1, z)):
        if allow_non_solid:
            if not is_air(terrain, body, 1) or terrain.observed_block_collision_boxes(body) != ():
                return False
        elif not is_dry_air(terrain, body):
            return False
    return True


def footprint_cells(x, level, z, dx=0., dz=0.):
    """Conservative horizontal bounds including both orders of axis movement."""
    def cells(origin, change):
        return range(floor(min(origin, origin + change) - _PLAYER_HALF_WIDTH),
                     floor(max(origin, origin + change) + _PLAYER_HALF_WIDTH) + 1)

    return ((a, level, b) for a in cells(x, dx) for b in cells(z, dz))


def support_cells(feet, *, include_lower=False) -> set[tuple[int, int, int]]:
    """Candidate blocks under the feet, without asserting contact or solid terrain.

    Sample just below the feet. For excavation exclusions, include the plane
    below the feet cell too, since vertical rounding can shift the sample.
    """
    x, y, z = feet
    level = floor(y - .01)
    cells = set(footprint_cells(x, level, z))
    if include_lower and level == floor(y):
        cells.update(footprint_cells(x, level - 1, z))
    return cells


def hit_within(hit, position, limit=None, *, face=None):
    distance=hit.distance
    return (hit.status=="hit" and hit.position==position and distance is not None and isfinite(distance)
            and distance>=0 and (limit is None or distance<=limit) and (face is None or hit.face==face))


def mining_face_hit(hit, position, limit=None):
    return hit.face in range(6) and hit_within(hit,position,limit)
