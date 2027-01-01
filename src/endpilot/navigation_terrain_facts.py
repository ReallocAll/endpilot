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


def enclosed_column(terrain, target, *, solid=dry_cube):
    """Check for dry air above target and two solid levels on all four sides."""
    x, y, z = target
    if dry_air(terrain, (x, y + 1, z)) is not True:
        return False
    return all(
        solid(terrain, (x + dx, y + dy, z + dz))
        for dx, dz in ((-1, 0), (1, 0), (0, -1), (0, 1))
        for dy in (0, 1)
    )


def blocked_diagonal_descent(terrain, target, side, *, solid=dry_cube):
    """A diagonal step down needs an intermediate axial landing."""
    x, y, z = target
    a, h, b = side
    if h != y + 1 or a == x or b == z:
        return False
    # A solid obstruction at foot height or a two-block void rules out
    # that intermediate walk. Unknown terrain proves neither condition.
    return all(solid(terrain, (i, h, j)) or (
        dry_air(terrain, (i, y, j)) is True and dry_air(terrain, (i, y - 1, j)) is True
    ) for i, j in ((a, z), (x, b)))


def local_step_stands(terrain, start, *, max_steps, radius, cleared=(), can_stand=dry_stand):
    """Shortlist stands via cardinal steps with at most one block of elevation change.

    Assume the origin, exclude it from results and bound each horizontal axis.
    Project cleared cells only for extra ascent/descent headroom. Every landing
    still requires can_stand(terrain, cell). This does not prove a route.
    """
    x, _, z = start
    def clear(cell):
        return cell in cleared or dry_air(terrain, cell) is True
    visited={start}
    level=[start]
    for _ in range(max_steps):
        next_frontier=[]
        for px,py,pz in level:
            for dx,dz in ((-1,0),(1,0),(0,-1),(0,1)):
                for dy in (0,1,-1):
                    target=px+dx,py+dy,pz+dz
                    if target in visited or abs(target[0]-x)>radius or abs(target[2]-z)>radius:
                        continue
                    if not can_stand(terrain, target):
                        continue
                    # Headroom above the source of a one-block ascent, and
                    # above the destination of a descent, must also be known.
                    if dy==1 and not clear((px,py+2,pz)):
                        continue
                    if dy==-1 and not clear((target[0],py+1,target[2])):
                        continue
                    visited.add(target)
                    next_frontier.append(target)
        level=next_frontier
        if not level:
            break
    return visited - {start}
