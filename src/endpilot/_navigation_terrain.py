"""Dry full-block terrain facts for navigation planning, not input authority."""

from dataclasses import dataclass
from enum import Enum, auto
from functools import cache
from itertools import product
from typing import Mapping

from .block_data import _lookup_state_ids, vanilla_block_state
from .blocks import _is_falling_block

type Cell = tuple[int, int, int]
type Layer = tuple[int, int | None]  # None is a read section with no secondary layer.
type Rows = Mapping[Cell, Layer]

_UNIT = ((0., 0., 0., 1., 1., 1.),)


class TerrainFit(Enum):
    CLEAR = auto()
    BLOCKED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class TerrainRoles:
    owners: frozenset[Cell]
    support: frozenset[Cell]
    body: frozenset[Cell]


def signed_section(cell: Cell) -> Cell:
    return cell[0] >> 4, cell[1] >> 4, cell[2] >> 4


def standing_box(a: Cell, b: Cell) -> TerrainRoles:
    """Include the stock standing body, full floor, and one-cell owner halo.

    A box can conservatively enumerate dependencies before planning. It does
    not prescribe a diagonal move or establish that any cells are clear.
    """
    if (len(a) != 3 or len(b) != 3 or any(type(v) is not int for v in (*a, *b))
            or a[1] != b[1] or not -63 <= a[1] <= 317
            or any(not -2**30 <= v < 2**30 for v in (*a, *b))):
        raise ValueError("invalid standing-height box")
    x0, x1 = sorted((a[0], b[0]))
    z0, z1 = sorted((a[2], b[2]))
    y = a[1]
    if 4 * (x1-x0+3) * (z1-z0+3) > 4096:
        raise ValueError("standing-height terrain box is too large")
    return TerrainRoles(
        frozenset(product(range(x0-1,x1+2),range(y-1,y+3),range(z0-1,z1+2))),
        frozenset(product(range(x0,x1+1),(y-1,),range(z0,z1+1))),
        frozenset(product(range(x0,x1+1),range(y,y+2),range(z0,z1+1))),
    )


def section_group(owners: frozenset[Cell]) -> tuple[Cell, ...] | None:
    """Return an adjacent face or complete 2×2×2 group of required sections."""
    keys = tuple(sorted({signed_section(p) for p in owners}))
    if not (1 <= len(keys) <= 4 or len(keys) == 8) or any(not -4 <= key[1] < 20 for key in keys):
        return None
    spans = tuple(max(axis) - min(axis) for axis in zip(*keys, strict=True))
    axes = sum(spans)
    # Preserve connected planar groups; three axes require a full cube.
    if max(spans) > 1 or (axes == 3 and len(keys) != 8) or (len(keys) == 2 and axes != 1):
        return None
    return keys


@dataclass(frozen=True, slots=True)
class _DryStates:
    air: int
    empty_body: frozenset[int]


@cache
def _dry_states() -> _DryStates:
    """Versioned stock state identities and explicit dry collision evidence."""
    def exact(name, shape, *, explicit_dry=False):
        name = "minecraft:" + name
        pair = _lookup_state_ids(name,{})
        state = None if pair is None else vanilla_block_state(pair[1],hashed=True)
        if state is None or state.name != name:
            raise ValueError("missing stock navigation state")
        boxes = state.dry_collision_boxes
        if boxes is None and not explicit_dry:
            boxes = state.collision_boxes
        if boxes != shape or state.is_air != (name=="minecraft:air"):
            raise ValueError("stock navigation shape changed")
        return pair[1]

    air = exact("air",())
    short_grass = exact("short_grass",(),explicit_dry=True)
    return _DryStates(air,frozenset((air,short_grass)))


def _full_dry_floor(state, boxes) -> bool:
    return state.unit_cube and boxes == _UNIT and not state.unsafe_support and state.friction == .6


def _dry_primary(row, states: _DryStates) -> int | None:
    if (type(row) is tuple and len(row)==2 and type(row[0]) is int
            and (row[1] is None or type(row[1]) is int and row[1]==states.air)):
        return row[0]
    return None


def _dry_body_cover(primary, state, states: _DryStates) -> bool:
    return primary in states.empty_body or (
        state.name == "minecraft:leaf_litter" and state.dry_collision_boxes == ())


@cache
def _contained(boxes) -> bool:
    # A box wholly inside a halo cell cannot enter a different owner's cell.
    # Unknown shapes and shapes extending out of their cell are not evidence.
    return boxes is not None and all(0 <= v <= 1 for box in boxes for v in box)


@cache
def _stock_primary_water() -> frozenset[int]:
    ids = set()
    for name in ("minecraft:water", "minecraft:flowing_water"):
        for depth in range(16):
            pair = _lookup_state_ids(name, {"liquid_depth": depth})
            state = None if pair is None else vanilla_block_state(pair[1], hashed=True)
            if state is None or state.name != name or pair[1] in ids:
                return frozenset()
            ids.add(pair[1])
    return frozenset(ids)


def _lower_exterior_water(pos, roles) -> bool:
    # Bound the fluid by its entire owner cell, not its rendered height.
    # Require both vertical and horizontal separation from the protected
    # sweep. The row remains a watched owner; fluid entering another cell
    # changes that cell's separately required dry proof.
    x, y, z = pos
    return (bool(roles.body and roles.support) and pos not in roles.support
            and all(y < by and (x,z) != (bx,bz) for bx,by,bz in roles.body)
            and all((x,z) != (sx,sz) for sx,_,sz in roles.support))


def fit_standing(start: Cell, end: Cell, rows: Rows) -> TerrainFit:
    """Prove a dry full-block cardinal sweep with its entire owner halo."""
    if start[1]!=end[1] or start[0]!=end[0] and start[2]!=end[2]:
        return TerrainFit.UNKNOWN
    roles=standing_box(start,end)
    try:
        states=_dry_states()
    except ValueError:
        return TerrainFit.UNKNOWN
    blocked=False
    unknown=False
    for pos in roles.owners:
        primary=_dry_primary(rows.get(pos),states)
        if primary is None:
            unknown=True
            continue
        state=vanilla_block_state(primary,hashed=True)
        if state is None:
            unknown=True
            continue
        if (state.name in ("minecraft:water","minecraft:flowing_water")
                and primary in _stock_primary_water() and _lower_exterior_water(pos,roles)):
            continue
        if (_is_falling_block(state.name)
                or state.unresolved_overhang and state.dry_collision_boxes is None
                and (not state.dry_owner_contained or pos in roles.body or pos in roles.support)):
            unknown=True
            continue
        boxes=state.dry_collision_boxes
        if boxes is None:
            boxes=state.collision_boxes
        if pos in roles.support:
            if primary==states.air:
                blocked=True
            elif not _full_dry_floor(state,boxes):
                unknown=True
        elif pos in roles.body:
            if boxes==_UNIT:
                blocked=True
            elif not _dry_body_cover(primary,state,states):
                unknown=True
        elif not (_contained(boxes) or boxes is None and state.dry_owner_contained):
            unknown=True
    return TerrainFit.UNKNOWN if unknown else TerrainFit.BLOCKED if blocked else TerrainFit.CLEAR
