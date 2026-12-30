"""Dry full-block terrain facts for navigation planning, not input authority."""

from dataclasses import dataclass
from enum import Enum, auto
from functools import cache
from itertools import product
from typing import Mapping

from .block_data import _lookup_state_ids, _vanilla_state_properties, vanilla_block_state
from .block_view import _is_falling_block

type Cell = tuple[int, int, int]
type Layer = tuple[int, int | None]  # None is a read section with no secondary layer.
type Rows = Mapping[Cell, Layer]

_UNIT = ((0., 0., 0., 1., 1., 1.),)
_GRASS_FLOOR = 3727763636
_DIRT_FLOOR = 2186211206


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


@dataclass(frozen=True, slots=True)
class RegisteredHalo:
    """A current registered view, projected to each required signed group."""
    groups: tuple[tuple[Cell, frozenset[Cell]], ...]
    ordinary_sand_support: bool = False

    @classmethod
    def from_owners(cls, owners: frozenset[Cell], *, ordinary_sand_support: bool = False):
        if not owners or len(owners) > 4096:
            raise ValueError("invalid backing scope")
        groups = {}
        for pos in owners:
            groups.setdefault(signed_section(pos), set()).add(pos)
        return cls(tuple((key, frozenset(cells)) for key, cells in sorted(groups.items())),
                   ordinary_sand_support)

    def for_roles(self, roles: TerrainRoles) -> frozenset[Cell]:
        keys = {signed_section(p) for p in roles.owners}
        return frozenset().union(*(cells for key, cells in self.groups if key in keys))


def standing_owners(bounds, low: int, high: int) -> frozenset[Cell]:
    """Union of complete standing planes, including one horizontal halo."""
    x0, z0, x1, z1 = bounds
    if not -63 <= low <= high <= 317:
        raise ValueError("invalid standing-height box")
    return frozenset(product(range(x0 - 1, x1 + 2), range(low - 1, high + 3), range(z0 - 1, z1 + 2)))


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
        standing_owners((x0, z0, x1, z1), y, y),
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
class _FeetCrossing:
    runtimes: frozenset[int]
    directions: frozenset[tuple[int, int]]
    floor: frozenset[int] | None = None
    opening: bool = False
    members: tuple[tuple[Cell, int], ...] = ()
    repeatable: bool = False
    whole_corridor: bool = False
    composed_openings: frozenset[tuple[int, tuple[int, int]]] = frozenset()
    # A composed opening can prove a complete initial cluster without
    # authorizing a later encounter or a general collision shape.
    departure_only: bool = False


@dataclass(frozen=True, slots=True)
class _DryStates:
    air: int
    empty_body: frozenset[int]
    dry_grass_feet: frozenset[int]
    crossings: tuple[_FeetCrossing, ...]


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
    feet = set()
    for name, index, runtime in (
        ("minecraft:short_dry_grass", 17496, 1208577191),
        ("minecraft:tall_dry_grass", 13226, 935230755),
    ):
        if _lookup_state_ids(name, {}) != (index, runtime):
            continue
        state = vanilla_block_state(runtime, hashed=True)
        if state is not None and state.name == name and not state.is_air and state.dry_feet_collision_boxes == ():
            feet.add(runtime)
    # One p2225 native ordinary-walk control: north/growth0, dry feet
    # along +X. This is not global collision data for wildflowers.
    flower_name = "minecraft:wildflowers"
    flower = _lookup_state_ids(flower_name, {"minecraft:cardinal_direction": "north", "growth": 0})
    crossings = []
    if flower == (22064, 558810419):
        state = vanilla_block_state(flower[1], hashed=True)
        if state is not None and not state.is_air and state.name == flower_name:
            crossings.append(_FeetCrossing(frozenset({flower[1]}), frozenset({(1, 0)})))
    # Matched native p2225 +Z walks on exact grass and dirt verify one
    # uncovered height0 snow cell both during crossing and at departure.
    # The two floors share the existing local dry support/friction proof.
    snow_name = "minecraft:snow_layer"
    snow = _lookup_state_ids(snow_name, {"height": 0, "covered_bit": False})
    floors = frozenset(runtime for name, index, runtime in (
        ("minecraft:grass_block", 16313, _GRASS_FLOOR),
        ("minecraft:dirt", 14825, _DIRT_FLOOR),
    ) if _lookup_state_ids(name, {}) == (index, runtime) and _equivalent_stock_floor(runtime))
    if snow == (1179, 3699616834) and floors:
        state = vanilla_block_state(snow[1], hashed=True)
        if (state is not None and not state.is_air and state.name == snow_name
                and state.collision_boxes == ()):
            crossings.append(_FeetCrossing(frozenset({snow[1]}), frozenset({(0, 1)}), floors, opening=True))
            # Two matched five-cell native +Z comparisons on grass
            # establish both repeated passage and continuous departure.
            if _GRASS_FLOOR in floors:
                crossings.append(_FeetCrossing(frozenset({snow[1]}), frozenset({(0, 1)}), frozenset({_GRASS_FLOOR}),
                                               opening=True, repeatable=True, whole_corridor=True))
    # Matched p2225 native +X and +Z walks on exact grass covered all
    # 32 wildflower identities in consecutive runs in each direction. Keep the older singleton
    # declaration above independently; this group has only the new grass/
    # air endpoint proof, not a general empty-body shape.
    flower_ids = set()
    for direction, index, runtimes in (
        ("north", 22064, (558810419, 3295291654, 4235213173, 228538776,
                         3896894751, 963259138, 3076212929, 3795879972)),
        ("east", 22072, (4005020328, 1048776783, 3989556902, 839551077,
                        3562338788, 3609293515, 1291893250, 621494289)),
        ("south", 22048, (3904042049, 4019484648, 940473023, 2140238030,
                         2931851757, 2101787060, 2487282907, 479665802)),
        ("west", 22056, (2174370418, 3254332437, 2132301324, 2504505247,
                        1391905446, 997494105, 1726133456, 2331267843)),
    ):
        for growth, runtime in enumerate(runtimes):
            if (_lookup_state_ids(flower_name, {"minecraft:cardinal_direction": direction,
                                               "growth": growth}) == (index+growth, runtime)
                    and (state := vanilla_block_state(runtime, hashed=True)) is not None
                    and state.name == flower_name and not state.is_air):
                flower_ids.add(runtime)
    if len(flower_ids) == 32 and _GRASS_FLOOR in floors:
        # Matched ordinary +Z departure on west/growth3 then passage on
        # north/growth1, with independently clear non-contact halo.
        crossings.append(_FeetCrossing(frozenset(flower_ids), frozenset({(1, 0), (0, 1)}), frozenset({_GRASS_FLOOR}),
                                       repeatable=True, whole_corridor=True,
                                       composed_openings=frozenset({(2504505247,(0,1))})))
    # Matched p2225 ordinary +X passes through one and two intact dry
    # pairs on grass without a movement difference.
    # This local contact proof does not declare either block globally empty.
    peony = "minecraft:peony"
    if (_lookup_state_ids(peony, {"upper_block_bit": 0}) == (22534, 1203451821)
            and _lookup_state_ids(peony, {"upper_block_bit": 1}) == (22535, 148145250)
            and _GRASS_FLOOR in floors
            and all((state := vanilla_block_state(runtime, hashed=True)) is not None
                    and state.name == peony and not state.is_air and state.friction == .6
                    for runtime in (1203451821, 148145250))):
        crossings.append(_FeetCrossing(frozenset({1203451821}), frozenset({(1, 0)}), frozenset({_GRASS_FLOOR}),
                                       members=(((0, 1, 0), 148145250),), repeatable=True))
    # The ordinary p2225 8012 control began inside this intact pair,
    # turned to -Z and left it on a dry grass floor. Only that directed
    # initial departure is calibrated, not arbitrary paired passage.
    paired = "minecraft:tall_grass"
    lower, upper = (18512, 4175527249), (18513, 3120220678)
    if (_lookup_state_ids(paired, {"upper_block_bit": 0}) == lower
            and _lookup_state_ids(paired, {"upper_block_bit": 1}) == upper
            and _GRASS_FLOOR in floors
            and all((state := vanilla_block_state(runtime, hashed=True)) is not None
                    and state.name == paired and not state.is_air and state.friction == .6
                    for _, runtime in (lower, upper))):
        crossings.append(_FeetCrossing(frozenset({lower[1]}), frozenset({(0, -1)}),
                                       frozenset({_GRASS_FLOOR}),
                                       members=(((0, 1, 0), upper[1]),),
                                       composed_openings=frozenset({(lower[1], (0, -1))}),
                                       departure_only=True))
    return _DryStates(air, frozenset((air, short_grass)), frozenset(feet), tuple(crossings))


def _full_dry_floor(state, boxes) -> bool:
    return state.unit_cube and boxes == _UNIT and not state.unsafe_support and state.friction == .6


def _equivalent_stock_floor(runtime):
    name = {_GRASS_FLOOR: "minecraft:grass_block", _DIRT_FLOOR: "minecraft:dirt"}.get(runtime)
    if name is None:
        return False
    state = vanilla_block_state(runtime, hashed=True)
    return (state is not None and state.name == name and not state.unresolved_overhang
            and state.dry_collision_boxes in (None, state.collision_boxes)
            and _full_dry_floor(state, state.collision_boxes)
            and not _vanilla_state_properties(name, runtime, hashed=True))


def _dry_primary(row, states: _DryStates) -> int | None:
    """Exact primary from absent or exact-air secondary; never rewrite the observed row."""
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


def dry_grass_feet_owners(rows: Rows) -> frozenset[Cell]:
    """Scoped opt-in for one verified stock material with absent or exact-air secondary."""
    try:
        states = _dry_states()
    except ValueError:
        return frozenset()
    contacts = {pos: row[0] for pos, row in rows.items()
                if type(row) is tuple and len(row) == 2 and type(row[0]) is int
                and row[0] in states.dry_grass_feet}
    # Each native comparison proved one material, not mixed treatment.
    if len(set(contacts.values())) != 1:
        return frozenset()
    candidates = frozenset(pos for pos, runtime in contacts.items()
                           if _dry_primary(rows[pos], states) == runtime)
    water = _stock_primary_water()
    if not water or any((primary := _dry_primary(row, states)) is None or primary in water
                        for row in rows.values()):
        return frozenset()
    return candidates


def _crossing_rule(primary, states: _DryStates, *, repeated: bool = False,
                   direction: tuple[int, int] | None = None) -> _FeetCrossing | None:
    matching = tuple(rule for rule in states.crossings if not rule.departure_only and primary in rule.runtimes)
    # Keep recognizing a contact when the requested direction has no proof.
    # The scope/edge checks below must refuse it, not ignore the material.
    matching = tuple(rule for rule in matching if direction in rule.directions) or matching
    if repeated:
        rule = next((rule for rule in matching if rule.repeatable), None)
        if rule is not None:
            return rule
    return next(iter(matching), None)


def _crossing_floor(pos: Cell, rule: _FeetCrossing, rows: Rows, direction: tuple[int, int]) -> bool:
    if rule.floor is None:
        return True
    x, y, z = pos
    dx, dz = direction
    states = _dry_states()
    return all(_dry_primary(rows.get((x+dx*i, y-1, z+dz*i)), states) in rule.floor
               for i in (-1, 0, 1))


def _crossing_members(root: Cell, rule: _FeetCrossing, rows: Rows) -> frozenset[Cell]:
    states = _dry_states()
    runtime = _dry_primary(rows.get(root), states)
    if runtime not in rule.runtimes:
        return frozenset()
    parts = {root: runtime}
    parts.update({tuple(a+b for a,b in zip(root, offset, strict=True)): runtime
                  for offset, runtime in rule.members})
    if any(_dry_primary(rows.get(pos), states) != runtime for pos, runtime in parts.items()):
        return frozenset()
    return frozenset(parts)



def complete_cluster_departure(start: Cell, direction: tuple[int, int], rows: Rows) -> tuple[Cell, Cell] | None:
    """Prove the first directed body sweep and its immediate rear-halo sweep.

    The initial cluster is never a stationary stance or later passage
    permission. Its members must be observed together in both role sets.
    """
    if abs(direction[0]) + abs(direction[1]) != 1:
        return None
    try:
        states = _dry_states()
    except ValueError:
        return None
    runtime = _dry_primary(rows.get(start), states)
    rule = next((rule for rule in states.crossings if rule.departure_only
                 and (runtime, direction) in rule.composed_openings
                 and direction in rule.directions and rule.members and rule.floor), None)
    if rule is None:
        return None
    dx, dz = direction
    x, y, z = start
    first, second = (x + dx, y, z + dz), (x + 2*dx, y, z + 2*dz)
    cluster = _crossing_members(start, rule, rows)
    contact = standing_box(start, first)
    trailing = standing_box(first, second)
    # Only the actually contacted floor is calibrated. Behind the opening
    # there is an ordinary noncontact owner, not another contact floor.
    if (not cluster or not cluster <= contact.body
            or not cluster <= trailing.owners - trailing.body - trailing.support
            or any(_dry_primary(rows.get(p), states) not in rule.floor for p in contact.support)
            or any(_dry_primary(rows.get(p), states) != states.air
                   for p in trailing.body)
            or fit_roles(contact, rows, _calibrated_cluster=cluster) is not TerrainFit.CLEAR
            or fit_roles(trailing, rows, _calibrated_cluster=cluster) is not TerrainFit.CLEAR):
        return None
    return first, second

def dry_calibrated_crossing(start: Cell, end: Cell, rows: Rows, *,
                            allow_opening: bool = False, allow_composed_opening: bool = False) -> frozenset[Cell]:
    """Scope a calibrated directed crossing, repeated cluster or departure."""
    if start[1] != end[1] or start[::2] == end[::2]:
        return frozenset()
    try:
        states = _dry_states()
    except ValueError:
        return frozenset()
    water = _stock_primary_water()
    ex, ez = end[0]-start[0], end[2]-start[2]
    direction = ((int(ex>0)-int(ex<0), int(ez>0)-int(ez<0))
                 if ex == 0 or ez == 0 else None)
    contacts = []
    members = set()
    member_ids = {runtime for rule in states.crossings if not rule.departure_only for _,runtime in rule.members}
    for pos, row in rows.items():
        primary = _dry_primary(row, states)
        if not water or primary is None or primary in water or primary in states.dry_grass_feet:
            return frozenset()
        if rule := _crossing_rule(primary, states, direction=direction):
            contacts.append((pos, row[1], rule))
        elif primary in member_ids:
            members.add(pos)
    if len(contacts) > 1:
        # An exact singleton may also belong to a separately calibrated
        # repeatable group. Select that profile for a multiple-contact proof.
        contacts = [(pos, layer, _crossing_rule(_dry_primary(rows[pos], states), states, repeated=True,
                                                 direction=direction))
                    for pos, layer, _ in contacts]
    # A repeated contact proof is restricted to the complete directed
    # standing corridor. Keep legacy singleton declarations global.
    if any(rule.repeatable for _, _, rule in contacts) and (start[0] == end[0] or start[2] == end[2]):
        try:
            owners = standing_box(start, end).owners
        except ValueError:
            return frozenset()
        local = [contact for contact in contacts if contact[0] in owners]
        if any(rule.repeatable for _, _, rule in local):
            if not owners <= rows.keys():
                return frozenset()
            contacts = local
            members &= owners
    composed = False
    opening_rule = next((rule for pos,_,rule in contacts if pos == start), None)
    if ((allow_opening or allow_composed_opening) and direction is not None
            and opening_rule is not None
            and (_dry_primary(rows.get(start), states),direction) in opening_rule.composed_openings
            and opening_rule.whole_corridor):
        roles = standing_box(start,end)
        if not roles.owners <= rows.keys():
            return frozenset()
        # Separate the whole owner halo from actual feet contacts. It may
        # use only an existing ordinary non-contact fit, never a passage
        # certificate. Do not expand earlier unrelated profile eligibility.
        outside = [(pos,profile) for pos,_,profile in contacts if pos not in roles.body]
        halo = frozenset(pos for pos,_ in outside)
        if (any(profile != opening_rule or pos not in roles.owners-roles.support-roles.body
                or pos[1] != start[1]
                for pos,profile in outside)
                or halo and fit_roles(TerrainRoles(halo,frozenset(),frozenset()),rows) is not TerrainFit.CLEAR):
            return frozenset()
        contacts = [contact for contact in contacts if contact[0] in roles.body]
        composed = True
    if not contacts:
        return frozenset()
    rule = contacts[0][2]
    if len(contacts) > 1 and (not rule.repeatable or any(item[2] != rule for item in contacts)):
        return frozenset()
    if len(rule.directions) == 1:
        # A legacy singleton opening may turn after its first proved edge.
        direction = next(iter(rule.directions))
    elif direction not in rule.directions:
        return frozenset()
    dx, dz = direction
    if rule.whole_corridor:
        if ex*dz != ez*dx or ex*dx+ez*dz <= 0:
            return frozenset()
        roles = standing_box(start, end)
        if (rule.floor is None or not roles.owners <= rows.keys()
                or any(_dry_primary(rows.get(p), states) not in rule.floor for p in roles.support)
                or _dry_primary(rows.get(end), states) != states.air):
            return frozenset()
        if _dry_primary(rows.get(start), states) != states.air and not composed:
            # A separately calibrated opening may start inside a continuous
            # initial contact run, not leave it and enter another run.
            run = {(start[0]+i*dx, start[1], start[2]+i*dz) for i in range(len(contacts))}
            if (not allow_opening or not rule.opening or run != {pos for pos, _, _ in contacts}
                    or any(_dry_primary(rows.get((start[0]+i*dx, start[1], start[2]+i*dz)), states) != states.air
                           for i in range(len(contacts), ex*dx+ez*dz+1))):
                return frozenset()
    roots = set()
    combined = set()
    for pos, _, observed_rule in contacts:
        x,y,z = pos
        # The exact contact and all its members already require a dry primary;
        # an explicitly observed air layer does not add collision.
        cluster = _crossing_members(pos, observed_rule, rows)
        if (y != start[1] or not _crossing_floor(pos, observed_rule, rows, direction)
                or not cluster or combined & cluster):
            return frozenset()
        if pos == start:
            # The legacy singleton or the explicit continuous opening
            # declaration remains a first-edge proof.
            if not composed and (not allow_opening or not rule.opening
                                 or len(contacts) != 1 and not rule.whole_corridor):
                return frozenset()
        else:
            px,pz = x-start[0],z-start[2]
            if ex*dz != ez*dx or px*dz != pz*dx or not 0 < px*dx+pz*dz < ex*dx+ez*dz:
                return frozenset()
        roots.add(pos)
        combined.update(cluster)
    if combined - roots != members:
        return frozenset()
    return frozenset(combined)


_SAND = 138639715
_GRAVEL = 1529044762
_SANDSTONE = 2754680827
# These exact stock states have evidence as stable terminal blocks, not
# permission to use any full collision cube as a gravity-chain cap.
# The additional registered low-halo cap does not change legacy sand support.
_SAND_BACKING_CAPS = ((_SANDSTONE, "minecraft:sandstone"),)
_REGISTERED_HALO_BACKING_CAPS = (*_SAND_BACKING_CAPS, (2150698529, "minecraft:stone"))
_REGISTERED_HALO_MATERIALS = {_GRAVEL: ("minecraft:gravel", _REGISTERED_HALO_BACKING_CAPS)}


def has_registered_halo_candidate(rows: Rows, feet_y: int) -> bool:
    return any(pos[1] < feet_y and row[0] in _REGISTERED_HALO_MATERIALS for pos, row in rows.items())


class UnprovedSand(ValueError):
    """The retained signed view cannot prove the support chain."""


@dataclass(frozen=True, slots=True)
class SandBacking:
    support: frozenset[Cell]
    halo: frozenset[Cell]
    dependencies: frozenset[Cell]
    halo_primary: frozenset[tuple[Cell, int]] = frozenset()


def _ordinary_cube(primary: int, expected: int, name: str) -> bool:
    if primary != expected:
        return False
    state = vanilla_block_state(primary, hashed=True)
    if state is None or state.name != name:
        return False
    boxes = state.dry_collision_boxes
    if boxes is None and not state.unresolved_overhang:
        boxes = state.collision_boxes
    return _full_dry_floor(state, boxes)


def _stable_backing_floor(primary: int, caps: tuple[tuple[int, str], ...]) -> bool:
    return any(_ordinary_cube(primary, runtime, name) for runtime, name in caps)


def _standing_side_halo(roles: TerrainRoles) -> frozenset[Cell]:
    # The ordinary grounded centerline stays apart from a full side cube.
    # Do not infer this for projected, airborne or diagonally swept roles.
    if not roles.body or not roles.support:
        return frozenset()
    y = min(p[1] for p in roles.body)
    feet = frozenset(p for p in roles.body if p[1] == y)
    a,b = min(feet),max(feet)
    if a[0] != b[0] and a[2] != b[2]:
        return frozenset()
    try:
        if roles != standing_box(a,b):
            return frozenset()
    except ValueError:
        return frozenset()
    across = 2 if a[0] != b[0] else 0
    return frozenset(p for p in roles.owners-roles.body-roles.support
                     if p[1] == y and (a == b or p[across] != a[across]))



def _backed_halo_owner(owner: Cell, lowest_feet: int | None, side_halo: frozenset[Cell]) -> bool:
    # Observation and final proof must agree on the same noncontact roles.
    return (lowest_feet is not None and owner[1] + 1 <= lowest_feet
            or owner in side_halo)

def prove_sand_backing(roles: TerrainRoles, rows: Rows, *,
                       registered: frozenset[Cell] | RegisteredHalo,
                       dirty: frozenset[Cell] = frozenset(),
                       allow_gravel_halo: bool = False) -> SandBacking:
    """Prove only ordinary sand support/halo from original registered rows.

    The caller still must prove all other body, floor and halo geometry
    with the original roles, retain these dependencies under its sole
    reader, and promote against the current receipt revision. No raw
    reply decoding, synthetic floors, input, or stance observation here.
    """
    registered_view = type(registered) is RegisteredHalo
    ordinary_sand = registered_view and registered.ordinary_sand_support
    halo_only = registered_view and not ordinary_sand
    if registered_view:
        registered = registered.for_roles(roles)
    if (not roles.owners or not roles.support <= roles.owners
            or not roles.body <= roles.owners or roles.support & roles.body
            or not roles.owners <= registered or len(registered) > 4096
            or section_group(registered) is None
            or roles.owners & dirty or not roles.owners <= rows.keys()):
        raise UnprovedSand("sand_owner_unavailable")
    states = _dry_states()

    def primary(pos):
        if pos not in registered or pos in dirty:
            raise UnprovedSand("sand_owner_unavailable")
        value = _dry_primary(rows.get(pos), states)
        if value is None:
            raise UnprovedSand("sand_dry_row_unavailable")
        return value

    support = set()
    halo = set()
    dependencies = set()
    halo_primary = set()
    # Only ordinary sand may supply feet support. The additional calibrated
    # gravity material is a non-contact low halo, never a floor or body.
    materials = {} if halo_only else {_SAND: ("minecraft:sand", _SAND_BACKING_CAPS)}
    if not ordinary_sand and (allow_gravel_halo or halo_only):
        materials.update(_REGISTERED_HALO_MATERIALS)
    proved = {material: set() for material in materials}
    lowest_feet = min((y for _, y, _ in roles.body), default=None)
    side_halo = _standing_side_halo(roles) if _SAND in materials else frozenset()
    # Deterministic finite walks: descend through distinct, pre-registered
    # owners only. A known missing owner is not evidence of an arbitrary cap.
    for owner in sorted(roles.owners):
        value = _dry_primary(rows[owner], states)
        if value not in materials:
            # A waterlogged ordinary gravity candidate must not silently
            # become a non-sand result that another caller might promote.
            row = rows[owner]
            if type(row) is tuple and row and type(row[0]) is int and row[0] in materials:
                raise UnprovedSand("sand_dry_row_unavailable")
            continue
        if owner in roles.body:
            raise UnprovedSand("sand_body_blocked")
        if owner in roles.support:
            if value != _SAND:
                raise UnprovedSand("sand_support_unproved")
            support.add(owner)
        elif _backed_halo_owner(owner, lowest_feet, side_halo if value == _SAND else frozenset()):
            halo.add(owner)
            halo_primary.add((owner, value))
        else:
            raise UnprovedSand("sand_halo_unproved")
        material = value
        name, caps = materials[material]
        x, y, z = owner
        chain = set()
        while True:
            pos = x, y, z
            if pos in proved[material]:
                break
            value = primary(pos)
            chain.add(pos)
            if _stable_backing_floor(value, caps):
                break
            if not _ordinary_cube(value, material, name):
                raise UnprovedSand("sand_backing_unproved")
            y -= 1
        proved[material].update(chain)
        dependencies.update(chain)
    return SandBacking(frozenset(support), frozenset(halo), frozenset(dependencies), frozenset(halo_primary))


def centered_backing_scope(start: Cell, target: Cell, registered) -> bool:
    # Only the already calibrated original positive adjacent rise. No
    # dynamic/halo view, approach, turn, descent or further height phase.
    return (type(registered) is frozenset
            and target == (start[0], start[1] + 1, start[2] + 1))


def prove_rise_support(lip: Cell, landing: Cell, rows: Rows, *, registered) -> SandBacking:
    if not centered_backing_scope(lip, landing, registered):
        raise UnprovedSand("sand_rise_scope_unavailable")
    proof = prove_sand_backing(rise_envelope(lip, landing), rows, registered=registered)
    # The physical comparison proves only stable actual support. No
    # new vertical noncontact or body role gets a backing exception.
    if not proof.support or proof.halo:
        raise UnprovedSand("sand_rise_support_unproved")
    return proof


def fit_standing(start: Cell, end: Cell, rows: Rows, *,
                 sand_registered: frozenset[Cell] | RegisteredHalo | None = None,
                 allow_gravel_halo: bool = False,
                 _grass_feet: frozenset[Cell] = frozenset(),
                 _calibrated_feet: frozenset[Cell] = frozenset(),
                 _calibrated_direction: tuple[int, int] | None = None) -> TerrainFit:
    """Prove a dry full-block cardinal sweep with its entire owner halo."""
    if start[1]!=end[1] or start[0]!=end[0] and start[2]!=end[2]:
        return TerrainFit.UNKNOWN
    roles = standing_box(start, end)
    backing = None
    if sand_registered is not None:
        if any(type(row := rows.get(pos)) is tuple and len(row) == 2 and (row[0] == _SAND or (allow_gravel_halo or type(sand_registered) is RegisteredHalo)
                    and row[0] == _GRAVEL)
               for pos in roles.owners):
            try:
                backing = prove_sand_backing(roles, rows, registered=sand_registered,
                                             allow_gravel_halo=allow_gravel_halo)
            except UnprovedSand:
                return TerrainFit.UNKNOWN
    # Only the standing cardinal feet row has paired stock proof. The
    # independent sand policy and the airborne/vertical fitters stay unchanged.
    feet = frozenset(p for p in roles.body & _grass_feet if p[1]==start[1]) if sand_registered is None else frozenset()
    calibrated = set()
    calibrated_cluster = set()
    if sand_registered is None and _calibrated_feet:
        try:
            states = _dry_states()
        except ValueError:
            return TerrainFit.UNKNOWN
        direction = end[0]-start[0], end[2]-start[2]
        for p in roles.owners & _calibrated_feet:
            rule = _crossing_rule(_dry_primary(rows.get(p), states), states,
                                  repeated=len(_calibrated_feet) > 1, direction=direction)
            if (rule is None or p[1] != start[1] or direction not in rule.directions
                    or (len(rule.directions) > 1 and _calibrated_direction is not None
                        and direction != _calibrated_direction)
                    or not _crossing_floor(p, rule, rows, direction)):
                continue
            if not rule.members:
                if p in roles.body:
                    calibrated.add(p)
                continue
            cluster = _crossing_members(p, rule, rows)
            # Only this directed center-line sweep, including its adjacent
            # halo, may use a complete observed contact cluster.
            if (cluster and cluster <= roles.owners & _calibrated_feet
                    and (p[0]-start[0])*direction[1] == (p[2]-start[2])*direction[0]):
                calibrated_cluster.update(cluster)
    return fit_roles(roles, rows, _sand_backing=backing, _standing_feet=feet,
                     _calibrated_feet=frozenset(calibrated),
                     _calibrated_cluster=frozenset(calibrated_cluster))


def fit_roles(roles: TerrainRoles, rows: Rows, *,
              dry_body: frozenset[Cell] | None = None, _sand_backing=None,
              _standing_feet: frozenset[Cell] = frozenset(),
              _calibrated_feet: frozenset[Cell] = frozenset(),
              _calibrated_cluster: frozenset[Cell] = frozenset(),
              _unproven: set[Cell] | None = None) -> TerrainFit:
    """Prove the full owner halo, limiting dry decorations by body role.

    For airborne phases, empty cover is allowed only in explicitly grounded
    body slots. Collision-empty cover never grants support.
    """
    if (not roles.owners or not roles.support <= roles.owners
            or not roles.body <= roles.owners or roles.support & roles.body):
        return TerrainFit.UNKNOWN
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
            if _unproven is not None:
                _unproven.add(pos)
            continue
        state=vanilla_block_state(primary,hashed=True)
        if state is None:
            unknown=True
            if _unproven is not None:
                _unproven.add(pos)
            continue
        if (state.name in ("minecraft:water","minecraft:flowing_water")
                and primary in _stock_primary_water() and _lower_exterior_water(pos,roles)):
            continue
        # Only the specific support/halo owners whose dry downward
        # chain was proved may bypass the ordinary falling-block veto.
        # The original roles (including fluid/body tests) stay intact.
        if (_sand_backing is not None
                and (pos in roles.support and pos in _sand_backing.support
                     and state.name == "minecraft:sand" and primary == 138639715
                     or pos not in roles.support | roles.body and (pos, primary) in _sand_backing.halo_primary)):
            continue
        if (dry_body is None and _sand_backing is None
                and pos in roles.body
                and (pos in _standing_feet and primary in states.dry_grass_feet
                     or pos in _calibrated_feet and _crossing_rule(primary, states) is not None
                     and (pos[0],pos[1]-1,pos[2]) in roles.support)):
            continue
        if (dry_body is None and _sand_backing is None and pos in _calibrated_cluster
                and pos not in roles.support):
            continue
        if (_is_falling_block(state.name)
                or state.unresolved_overhang and state.dry_collision_boxes is None
                and (not state.dry_owner_contained or pos in roles.body or pos in roles.support)):
            unknown=True
            if _unproven is not None:
                _unproven.add(pos)
            continue
        boxes=state.dry_collision_boxes
        if boxes is None:
            boxes=state.collision_boxes
        if pos in roles.support:
            if primary==states.air:
                blocked=True
            elif not _full_dry_floor(state,boxes):
                unknown=True
                if _unproven is not None:
                    _unproven.add(pos)
        elif pos in roles.body:
            if boxes==_UNIT:
                blocked=True
            elif not (primary == states.air or _dry_body_cover(primary, state, states)
                      and (dry_body is None or pos in dry_body)):
                unknown=True
                if _unproven is not None:
                    _unproven.add(pos)
        elif not (_contained(boxes) or boxes is None and state.dry_owner_contained):
            unknown=True
            if _unproven is not None:
                _unproven.add(pos)
    return TerrainFit.UNKNOWN if unknown else TerrainFit.BLOCKED if blocked else TerrainFit.CLEAR


def rise_envelope(lip: Cell, landing: Cell) -> TerrainRoles:
    """Full support and peak headroom for one cardinal +1 transition."""
    x, y, z = lip
    a, b, c = landing
    if b != y + 1 or abs(a - x) + abs(c - z) != 1:
        raise ValueError("expected a cardinal one-block rise")
    lower = standing_box(lip, lip)
    upper = standing_box((x, b, z), landing)
    # The nominal jump peaks above 1.25 blocks; the 1.8-block body
    # needs a third row above the lower stance, on both sides.
    body = lower.body | upper.body | {(x, y + 3, z), (a, y + 3, c)}
    return TerrainRoles(lower.owners | upper.owners, lower.support | {(a, y, c)}, body)


def drop_phases(lip: Cell, landing: Cell, stop: Cell) -> tuple[TerrainRoles, ...]:
    """Prove the whole lower runout, transit and airborne coast separately."""
    dx, dy, dz = (b - a for a, b in zip(lip, landing, strict=True))
    if (dy not in (-1, -2) or abs(dx) + abs(dz) != 1
            or stop not in tuple((lip[0] + n * dx, landing[1], lip[2] + n * dz) for n in (2, 3))):
        raise ValueError("expected a cardinal one- or two-block drop with a short lower runway")
    upper_landing = landing[0], lip[1], landing[2]
    upper_stop = stop[0], lip[1], stop[2]
    top = standing_box(lip, lip)
    bottom = standing_box(landing, stop)
    upper = standing_box(lip, upper_landing)
    fall = standing_box(landing, landing)
    coast = standing_box(lip, upper_stop)
    if dy == -2:
        # The body can pass through the intermediate height along the lower
        # runway; it does not stand on an intermediary support plane.
        middle = standing_box((landing[0], landing[1] + 1, landing[2]),
                              (stop[0], stop[1] + 1, stop[2]))
        fall = TerrainRoles(fall.owners | middle.owners, frozenset(), fall.body | middle.body)
    return (top, bottom, TerrainRoles(upper.owners | fall.owners, frozenset(), upper.body | fall.body),
            TerrainRoles(coast.owners, frozenset(), coast.body))


def fit_rise(lip: Cell, landing: Cell, rows: Rows, *,
             sand_registered: frozenset[Cell] | None = None) -> TerrainFit:
    backing = None
    if sand_registered is not None:
        try:
            backing = prove_rise_support(lip, landing, rows, registered=sand_registered)
        except UnprovedSand:
            return TerrainFit.UNKNOWN
    return fit_roles(rise_envelope(lip, landing), rows, dry_body=frozenset((lip, landing)),
                     _sand_backing=backing)


def fit_drop(lip: Cell, landing: Cell, stop: Cell, rows: Rows) -> TerrainFit:
    top, bottom, transit, coast = drop_phases(lip, landing, stop)
    direct = lip[1] - landing[1] == 2
    states = (
        fit_roles(top, rows, dry_body=frozenset()),
        fit_roles(bottom, rows, dry_body=frozenset() if direct else None),
        fit_roles(transit, rows, dry_body=frozenset() if direct else transit.body & bottom.body),
        fit_roles(coast, rows, dry_body=frozenset()),
    )
    return (TerrainFit.UNKNOWN if TerrainFit.UNKNOWN in states else
            TerrainFit.BLOCKED if TerrainFit.BLOCKED in states else TerrainFit.CLEAR)
