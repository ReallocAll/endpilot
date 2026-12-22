"""Conservative dry bounds for passive stock p2225 block actors."""

from ._navigation_terrain import Cell, Rows, _UNIT, _dry_primary, _dry_states
from .block_data import BlockCollisionBoxes, _vanilla_state_properties, vanilla_block_state

_BED_BOX = ((0., 0., 0., 1., 9 / 16, 1.),)
_UNIT_ACTORS = {"minecraft:barrel": "Barrel", "minecraft:furnace": "Furnace",
                "minecraft:lit_furnace": "Furnace"}
_CHESTS = frozenset(("minecraft:chest", "minecraft:trapped_chest"))
_PAIR_AXIS = {"north": (1, 0), "south": (1, 0), "west": (0, 1), "east": (0, 1)}


def opaque_actor_bound(pos: Cell, row: tuple[int, int | None], rows: Rows, *, kind: str
                       ) -> tuple[BlockCollisionBoxes, frozenset[Cell]] | None:
    """Return a disjoint-only obstacle bound and every cell the proof depends on.

    `row` and dependency rows must be from one current stock signed view.
    The caller must watch all returned cells before using the bound. Nothing
    here grants standing/support, body passability, or interaction.
    """
    states = _dry_states()
    primary = _dry_primary(row, states)
    state = None if primary is None else vanilla_block_state(primary, hashed=True)
    if state is None or state.unresolved_overhang:
        return None
    name, boxes = state.name, state.collision_boxes
    own = frozenset((pos,))
    # The inline root kind checks state consistency only; no payload
    # fields or actor kind can turn a block into executable geometry.
    if name == "minecraft:bed" and kind == "Bed" and boxes == _BED_BOX:
        return _BED_BOX, own
    if name in _UNIT_ACTORS and kind == _UNIT_ACTORS[name] and boxes == _UNIT:
        return _UNIT, own
    # The only p2225 jukebox state is owner-contained regardless of disc data.
    if name == "minecraft:jukebox" and kind == "Jukebox" and primary == 1605519270:
        return _UNIT, own
    if name not in _CHESTS or kind != "Chest":
        return None
    properties = _vanilla_state_properties(name, primary, hashed=True)
    if not properties or properties.keys() != {"minecraft:cardinal_direction"}:
        return None
    axes = _PAIR_AXIS.get(properties["minecraft:cardinal_direction"])
    if axes is None:
        return None
    x, y, z = pos
    dx, dz = axes
    sides = (x - dx, y, z - dz), (x + dx, y, z + dz)
    for side in sides:
        secondary = _dry_primary(rows.get(side), states)
        neighbor = None if secondary is None else vanilla_block_state(secondary, hashed=True)
        if neighbor is None or neighbor.name == "minecraft:chest" or neighbor.name.endswith("_chest"):
            return None
    # A singleton may be boxed by its whole cell without claiming exact shape.
    return _UNIT, own.union(sides)
