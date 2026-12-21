"""Dry full-block terrain facts for navigation planning, not input authority."""

from dataclasses import dataclass
from enum import Enum, auto
from functools import cache
from itertools import pairwise, product
from typing import Mapping

from .block_data import _is_falling_block, _lookup_state_ids, vanilla_block_state

type Cell = tuple[int, int, int]
type Layer = tuple[int, int | None]  # None is a read section with no secondary layer.
type Rows = Mapping[Cell, Layer]

_UNIT = ((0., 0., 0., 1., 1., 1.),)
_SAND = 138639715
_SANDSTONE = 2754680827
_SAND_DEPTH = 4  # Descendants read, not a claim about how deep sand can be.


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


def dry_body_open(row) -> bool:
    """Eligibility only; a route still has to prove support and clearance."""
    states = _dry_states()
    primary = _dry_primary(row,states)
    state = vanilla_block_state(primary,hashed=True) if primary is not None else None
    return state is not None and _dry_body_cover(primary,state,states)


@cache
def _level_top_slab() -> int | None:
    pair = _lookup_state_ids("minecraft:dark_oak_slab", {"minecraft:vertical_half": "top"})
    return 2459293329 if pair == (2605, 2459293329) else None


@cache
def _sand_shapes() -> bool:
    for block, ids in (("minecraft:sand", (9807, _SAND)), ("minecraft:sandstone", (6994, _SANDSTONE))):
        if _lookup_state_ids(block,{}) != ids:
            return False
        state = vanilla_block_state(ids[1],hashed=True)
        if (state is None or state.name != block or state.unresolved_overhang or state.is_air
                or not _full_dry_floor(state, state.dry_collision_boxes
                                       if state.dry_collision_boxes is not None else state.collision_boxes)):
            return False
    return True


def dry_sand(row) -> bool:
    return (row is not None and row[0]==_SAND and row[1] in (None,_dry_states().air) and _sand_shapes())


def sand_shadow(owners, keys, feet_y):
    # Only registered sections, and only the possible level or one-down band.
    below=frozenset((x,y-d,z) for x,y,z in owners if feet_y-2<=y<=feet_y-1
                    for d in range(1,_SAND_DEPTH+1) if signed_section((x,y-d,z)) in keys)-owners
    return below if len(below)+len(owners)<=4096 else frozenset()


def sand_foundations(rows, owners, dirty, feet_y):
    """Return backed sand tops and their exact, clean downward dependencies."""
    tops,dependencies=set(),set()
    sandstone=(_SANDSTONE,None),(_SANDSTONE,_dry_states().air)
    for x,y,z in owners:
        if feet_y-2<=y<=feet_y-1 and dry_sand(rows.get((x,y,z))):
            column=[]
            for d in range(1,_SAND_DEPTH+1):
                pos=x,y-d,z
                row=rows.get(pos)
                if pos in dirty:
                    break
                column.append(pos)
                if row in sandstone:
                    tops.add((x,y,z))
                    dependencies.update(column)
                    break
                if not dry_sand(row):
                    break
    return frozenset(tops),frozenset(dependencies)


def _contained(boxes) -> bool:
    # A box wholly inside a halo cell cannot enter a different owner's cell.
    # Unknown shapes and shapes extending out of their cell are not evidence.
    return boxes is not None and all(0 <= v <= 1 for box in boxes for v in box)


def fit(roles: TerrainRoles, rows: Rows, *, dry_body: frozenset[Cell] | None = None,
        sand_floors: frozenset[Cell] | None = None) -> TerrainFit:
    """Check the complete dry footprint; no missing data, cache, or fallback.

    A caller may restrict the known empty decoration to part of the body
    (for example, the lower part of a drop). Shape is not a support grant.
    """
    return _fit(roles, rows, dry_body=dry_body, sand_floors=sand_floors)


def fit_standing(start: Cell, end: Cell, rows: Rows, *, feet_y: float,
                 admit_top_slab: bool = False, sand_floors: frozenset[Cell] | None = None) -> TerrainFit:
    """Prove every column of a cardinal standing sweep at the given plane.

    Require each floor face to cover its whole column, with empty dry body
    volume above it. This is stronger than support at the two cell centers.
    Signed owners and the adjoining halo stay on the integer grid.
    """
    if start[1]!=feet_y or end[1]!=feet_y or start[0]!=end[0] and start[2]!=end[2]:
        return TerrainFit.UNKNOWN
    return _fit(standing_box(start,end),rows,dry_body=None,sand_floors=sand_floors,
                feet_y=feet_y,admit_top_slab=admit_top_slab)


def projected_standing_owners(cells: tuple[Cell, ...], rows: Rows) -> frozenset[Cell] | None:
    """Re-prove the actual cardinal sweep, not the frontier that chose it."""
    if len(cells)<2:
        return None
    feet=cells[0][1]
    needed=set()
    for a,b in pairwise(cells):
        if (abs(a[0]-b[0])+abs(a[2]-b[2])!=1
                or fit_standing(a,b,rows,feet_y=feet) is not TerrainFit.CLEAR):
            return None
        # Each edge includes both endpoint footprints and the adjacent halo.
        needed.update(standing_box(a,b).owners)
    return frozenset(needed)


def _fit(roles, rows, *, dry_body, feet_y=None, admit_top_slab=False, sand_floors=None):
    if (not roles.owners or not roles.support<=roles.owners or not roles.body<=roles.owners
            or roles.support & roles.body):
        return TerrainFit.UNKNOWN
    try:
        states = _dry_states()
    except ValueError:
        return TerrainFit.UNKNOWN
    blocked = unknown = False
    lowest_feet = min((y for _,y,_ in roles.body),default=None) if sand_floors else None
    for pos in roles.owners:
        row = rows.get(pos)
        primary = _dry_primary(row,states)
        if primary is None:
            unknown = True
            continue
        if lowest_feet is not None and primary == _SAND and dry_sand(row):
            if pos in roles.body:
                blocked = True
            elif pos in roles.support:
                unknown |= pos not in sand_floors
            else:
                # Exactly downward-moving stock sand cannot enter a sweep
                # above its highest face. This grants no support or ground.
                unknown |= pos not in sand_floors and pos[1]+1>lowest_feet
            continue
        state = vanilla_block_state(primary, hashed=True)
        if (state is None or _is_falling_block(state.name)
                or (state.unresolved_overhang and state.dry_collision_boxes is None)):
            unknown = True
            continue
        boxes = state.dry_collision_boxes
        if boxes is None:
            boxes = state.collision_boxes
        if pos in roles.support:
            if primary == states.air:
                blocked = True
                continue
            # Keep the existing native-backed top-slab scope. Its exact shape
            # shares the same footprint and top-plane proof as a full block.
            floor = _full_dry_floor(state,boxes) or (
                admit_top_slab and primary == _level_top_slab() and state.name == "minecraft:dark_oak_slab"
                and boxes == ((0.,.5,0.,1.,1.,1.),) and not state.unsafe_support and state.friction == .6)
            if not floor or feet_y is not None and pos[1]+boxes[0][4]!=feet_y:
                unknown = True
        elif pos in roles.body:
            # Collision-free dry ground cover is not a floor or generic air.
            empty_cover = _dry_body_cover(primary,state,states)
            if boxes == _UNIT:
                blocked = True
            elif not (primary == states.air or empty_cover and (dry_body is None or pos in dry_body)):
                unknown = True
        elif not (_contained(boxes) or boxes is None and state.dry_owner_contained):
            unknown = True
    return TerrainFit.UNKNOWN if unknown else TerrainFit.BLOCKED if blocked else TerrainFit.CLEAR


def rise_envelope(lip: Cell, landing: Cell) -> TerrainRoles:
    """Dry geometry for a cardinal +1, not a model of the jump."""
    x,y,z=lip
    a,b,c=landing
    if b != y+1 or abs(a-x)+abs(c-z) != 1:
        raise ValueError("expected a cardinal one-block rise")
    lower=standing_box(lip,lip)
    upper=standing_box((x,b,z),landing)
    # Peak feet rise over 1.25 blocks; the 1.8-block body needs y+3.
    body=lower.body|upper.body|{(x,y+3,z),(a,y+3,c)}
    return TerrainRoles(lower.owners|upper.owners,lower.support|{(a,y,c)},body)


def drop_phases(lip: Cell, landing: Cell, lower_target: Cell) -> tuple[TerrainRoles, ...]:
    """Sweeps for upper stance, lower span, transit, and pre-contact coast."""
    dx, dy, dz = (b-a for a,b in zip(lip,landing,strict=True))
    if (dy != -1 or abs(dx)+abs(dz) != 1 or
            lower_target not in tuple((lip[0]+n*dx,landing[1],lip[2]+n*dz) for n in (2,3))):
        raise ValueError("expected a cardinal one-block drop with a short lower runway")
    upper_landing = landing[0],lip[1],landing[2]
    upper_target = lower_target[0],lip[1],lower_target[2]
    top = standing_box(lip,lip)
    bottom = standing_box(landing,lower_target)
    upper = standing_box(lip,upper_landing)
    fall = standing_box(landing,landing)
    coast = standing_box(lip,upper_target)
    return (top,bottom,TerrainRoles(upper.owners|fall.owners,frozenset(),upper.body|fall.body),
            TerrainRoles(coast.owners,frozenset(),coast.body))
