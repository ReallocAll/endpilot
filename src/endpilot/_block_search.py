"""Spherical block searches over received sections and sparse updates."""

from collections.abc import Iterator
from math import isqrt


def _sphere_is_covered(radius: int, resolved: int) -> bool:
    # Each X/Y row contains an odd number of Z coordinates. Stop once the
    # sphere needs more cells than the cache resolved, even for large radii.
    remaining = resolved
    squared = radius * radius
    for dx in range(-radius, radius + 1):
        cross_section = squared - dx * dx
        span = isqrt(cross_section)
        for dy in range(-span, span + 1):
            remaining -= 2 * isqrt(cross_section - dy * dy) + 1
            if remaining < 0:
                return False
    return remaining == 0


def _palette_miss(world, sx, sy, sz, names, ids):
    column = world._columns[sx, sz]
    # Updated primary cells need not occur in the original palette.
    chunk = column.received[sy]
    if column.updates.get(sy):
        return False
    if chunk is None:
        return bool(names) and "minecraft:air" not in names
    if not chunk.storages:
        return True
    palette = chunk.storages[0].palette
    if ids:
        return ids.isdisjoint(palette)
    for runtime_id in palette:
        if world._runtime_air(runtime_id):
            if "minecraft:air" in names:
                return False
        else:
            state = world._vanilla_state(runtime_id)
            if state is not None and state.name in names:
                return False
    return True


def sphere_positions(
    world, center: tuple[int, int, int], radius: int, names: set[str], ids: set[int],
) -> Iterator[tuple[tuple[int, int, int], int]]:
    cx, cy, cz = center
    squared = radius * radius
    # A missing pole proves that the search is incomplete. Only then
    # can we omit resolved non-matches from the sphere coverage count.
    column = world._columns.get((cx >> 4, cz >> 4))
    prune = (world._collect_navigation_reads is None and (names or ids)
             and (column is None or any(
                 y >> 4 not in column.received and (cx, y, cz, 0) not in column.updates.get(y >> 4, {})
                 for y in (cy - radius, cy + radius)
             )))
    for sx, sy, sz in world._received_sections():
        lo_x, lo_y, lo_z = 16 * sx, 16 * sy, 16 * sz
        if lo_z > cz + radius or lo_z + 15 < cz - radius:
            continue
        if prune and _palette_miss(world, sx, sy, sz, names, ids):
            continue
        for x in range(max(lo_x, cx - radius), min(lo_x + 15, cx + radius) + 1):
            cross_section = squared - (x - cx) ** 2
            span = isqrt(cross_section)
            for y in range(max(lo_y, cy - span), min(lo_y + 15, cy + span) + 1):
                remaining = cross_section - (y - cy) ** 2
                depth = isqrt(remaining)
                for z in range(max(lo_z, cz - depth), min(lo_z + 15, cz + depth) + 1):
                    yield (x, y, z), squared - remaining + (z - cz) ** 2
    for x, y, z in world._sparse_positions():
        distance = (x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2
        if distance <= squared:
            yield (x, y, z), distance
