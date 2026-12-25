"""Proof of bounded ordinary dry sand backing, not a movement grant."""

from dataclasses import dataclass, field
from itertools import pairwise
from typing import Callable

from ._navigation_terrain import (
    Cell, Rows, TerrainRoles, RegisteredHalo, _dry_primary, _dry_states, _full_dry_floor,
    TerrainFit, fit_roles, section_group, signed_section, standing_box, rise_envelope, drop_role_specs,
)
from .block_data import vanilla_block_state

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


def reserve_sand_descendants(registered: frozenset[Cell],
                             possible_floors: frozenset[Cell], *,
                             global_remaining: int) -> frozenset[Cell]:
    """Reserve possible downward chains before the original request.

    Include only downward rows in already declared signed sections and
    fail atomically on insufficient action-wide remaining row budget.
    This does not widen a packet scope or inspect an unregistered reply.
    The caller accounts for other windows when giving global_remaining.
    """
    if (not registered or not possible_floors <= registered
            or type(global_remaining) is not int or not 0 <= global_remaining <= 4096
            or len(registered) > 4096 or section_group(registered) is None):
        raise UnprovedSand("sand_registration_unavailable")
    keys = frozenset(signed_section(p) for p in registered)
    extra = set()
    for x, y, z in possible_floors:
        for below in range(y - 1, -65, -1):
            pos = (x, below, z)
            if signed_section(pos) not in keys:
                break
            if pos not in registered:
                extra.add(pos)
                if len(extra) > global_remaining or len(registered) + len(extra) > 4096:
                    raise UnprovedSand("sand_registration_budget")
    return frozenset(extra)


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


def _backing_chain(owner, primary, material, name, caps, already=frozenset()):
    """Exact ordinary cube chain; no contact/phase qualification."""
    x,y,z = owner
    chain = set()
    while True:
        pos = x,y,z
        if pos in already:
            break
        value = primary(pos)
        chain.add(pos)
        if _stable_backing_floor(value, caps):
            break
        if not _ordinary_cube(value, material, name):
            raise UnprovedSand("sand_backing_unproved")
        y -= 1
    return frozenset(chain)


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
        chain = _backing_chain(owner, primary, material, name, caps, proved[material])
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


def sand_route_dependencies(cells: tuple[Cell, ...], rows: Rows, *,
                            registered: frozenset[Cell] | RegisteredHalo,
                            allow_gravel_halo: bool = False, centered_rise: bool = False) -> frozenset[Cell]:
    """Re-prove the exact backing chains of the selected ordinary sweeps."""
    if centered_rise:
        if len(cells) != 2 or allow_gravel_halo:
            raise UnprovedSand("sand_rise_scope_unavailable")
        return prove_rise_support(*cells, rows, registered=registered).dependencies
    return frozenset().union(*(
        prove_sand_backing(standing_box(a, b), rows, registered=registered,
                           allow_gravel_halo=allow_gravel_halo).dependencies
        for a, b in pairwise(cells)))


@dataclass(frozen=True, slots=True)
class AdjacentSandNeed:
    owners: frozenset[Cell]
    known: frozenset[Cell]


def adjacent_sand_need(roles: TerrainRoles, rows: Rows, *,
                       registered: frozenset[Cell],
                       charge: Callable[[], None] | None = None,
                       _observation: "AdjacentSandObservation | None" = None) -> AdjacentSandNeed | None:
    """Observation-only need for one adjacent lower signed group.

    This deliberately does not return SandBacking or TerrainFit.CLEAR.
    All non-sand roles must already be independently clear; incomplete
    exact ordinary sand chains may ask for their adjacent lower owners.
    No route or movement is granted from a pending chain.
    """
    if (not roles.owners or not roles.support <= roles.owners
            or not roles.body <= roles.owners or roles.support & roles.body
            or not roles.owners <= rows.keys() <= registered
            or len(registered) > 4096 or section_group(registered) is None):
        return None
    if _observation is not None and (_observation.rows is not rows or _observation.registered != registered):
        return None
    keys = {signed_section(p) for p in registered}
    states = _dry_states()
    known = set(roles.owners)
    missing = set()
    lowest = min((y for _, y, _ in roles.body), default=None)
    side_halo = _standing_side_halo(roles)
    for owner in sorted(roles.owners):
        # Observation eligibility is stricter than the full role fitter.
        # A singleton cannot claim lower exterior water.
        singleton = frozenset({owner})
        role = TerrainRoles(singleton, roles.support & singleton, roles.body & singleton)
        if _observation is None:
            if charge is not None:
                charge()
            primary = _dry_primary(rows.get(owner), states)
            ordinary = primary not in (None, _SAND) and fit_roles(role, rows) is TerrainFit.CLEAR
        else:
            primary, ordinary = _observation.role(role, owner)
        if primary is None:
            return None
        if primary != _SAND:
            if not ordinary:
                return None
            continue
        if (owner in roles.body or owner not in roles.support
                and not _backed_halo_owner(owner, lowest, side_halo)):
            return None
        x, y, z = owner
        while True:
            if _observation is None and charge is not None:
                charge()
            pos = (x, y, z)
            if pos not in rows:
                if _observation is not None:
                    _observation.chain(pos)
                # Only an intact chain ending on the last registered
                # signed row can request one adjacent lower section.
                if (pos in registered or signed_section(pos) in keys or y < -64
                        or y & 15 != 15 or signed_section((x, y + 1, z)) not in keys):
                    return None
                missing.update((x, h, z) for h in range(y, y - 16, -1))
                if len(registered | missing) > 4096:
                    return None
                break
            known.add(pos)
            if _observation is None:
                value = _dry_primary(rows[pos], states)
                cap = _stable_backing_floor(value, _SAND_BACKING_CAPS)
                sand = _ordinary_cube(value, _SAND, "minecraft:sand")
            else:
                cap, sand = _observation.chain(pos)
            if cap:
                break
            if not sand:
                return None
            y -= 1
    if (_observation is None and not missing) or section_group(registered | missing) is None:
        return None
    return AdjacentSandNeed(frozenset(missing), frozenset(known))

@dataclass(slots=True)
class AdjacentSandObservation:
    """One immutable receipt's observation-only edge facts, not movement."""
    rows: Rows
    registered: frozenset[Cell]
    charge: Callable[[], None]
    _primary: dict = field(default_factory=dict, init=False)
    _roles: dict = field(default_factory=dict, init=False)
    _chain: dict = field(default_factory=dict, init=False)
    _edges: dict = field(default_factory=dict, init=False)

    def primary(self, pos):
        if pos not in self._primary:
            self._primary[pos] = _dry_primary(self.rows.get(pos), _dry_states())
        return self._primary[pos]

    def role(self, roles, pos):
        key = pos, pos in roles.support, pos in roles.body
        if key not in self._roles:
            self.charge()
            primary = self.primary(pos)
            self._roles[key] = primary, (
                primary not in (None, _SAND) and fit_roles(roles, self.rows) is TerrainFit.CLEAR)
        return self._roles[key]

    def chain(self, pos):
        if pos not in self._chain:
            self.charge()
            value = self.primary(pos)
            self._chain[pos] = (_stable_backing_floor(value, _SAND_BACKING_CAPS),
                                _ordinary_cube(value, _SAND, "minecraft:sand"))
        return self._chain[pos]

    def edge(self, a, b):
        if a[1] != b[1] or abs(a[0]-b[0]) + abs(a[2]-b[2]) > 1:
            return None
        self.charge()
        key = tuple(sorted((a, b)))
        if key not in self._edges:
            self._edges[key] = adjacent_sand_need(standing_box(a, b), self.rows,
                registered=self.registered, _observation=self)
        return self._edges[key]

    def request(self, cells):
        known, missing = set(), set()
        for a, b in pairwise(cells):
            need = self.edge(a, b)
            if need is None:
                return None
            known.update(need.known)
            missing.update(need.owners)
        if not missing or len(self.registered | missing) > 4096 or section_group(self.registered | missing) is None:
            return None
        return AdjacentSandNeed(frozenset(missing), frozenset(known))

@dataclass(frozen=True, slots=True)
class PhaseProof:
    fit: TerrainFit
    dependencies: frozenset[Cell]
    refusal: tuple[str, Cell | None] | None = None


@dataclass(frozen=True, slots=True)
class PhaseRouteProof:
    cells: tuple[Cell,...]
    dependencies: frozenset[Cell]


@dataclass(slots=True)
class ExperimentalPhaseContext:
    """One current registered receipt, experimental exact phase geometry only."""
    rows: Rows
    registered: frozenset[Cell]
    charge: Callable[[], None]
    facts: dict = field(default_factory=dict, init=False)
    anchors: dict = field(default_factory=dict, init=False)
    proofs: dict = field(default_factory=dict, init=False)

    def chain(self, owner):
        def primary(pos):
            self.charge()
            value = _dry_primary(self.rows.get(pos), _dry_states())
            if pos not in self.registered or value is None:
                raise UnprovedSand("sand_dry_row_unavailable")
            return value
        if owner not in self.facts:
            try: self.facts[owner] = _backing_chain(owner, primary, _SAND, "minecraft:sand", _SAND_BACKING_CAPS)
            except UnprovedSand: self.facts[owner] = None
        return self.facts[owner]

    def anchor(self, owner):
        if owner not in self.anchors:
            x,y,z = owner
            roles = standing_box((x,y+1,z),(x,y+1,z))
            for _ in roles.owners: self.charge()
            value = None
            try:
                proof = prove_sand_backing(roles,self.rows,registered=self.registered)
                if owner in proof.support and fit_roles(roles,self.rows,_sand_backing=proof) is TerrainFit.CLEAR:
                    value = roles.owners | proof.dependencies
            except UnprovedSand: pass
            self.anchors[owner] = value
        return self.anchors[owner]

    def prove_phase(self, roles, dry_body=None, axis=None):
        key = roles,dry_body,axis
        if key not in self.proofs:
            self.proofs[key] = self._prove(roles,dry_body,axis)
        return self.proofs[key]

    def _prove(self, roles, dry_body, axis):
        self.charge()
        missing = roles.owners - (self.registered & self.rows.keys())
        if (not roles.body or missing or not self.rows.keys() <= self.registered
                or roles.support & roles.body or not roles.body|roles.support <= roles.owners):
            return PhaseProof(TerrainFit.UNKNOWN,frozenset(),("owner",min(missing) if missing else None))
        lowest = {}
        for x,y,z in roles.body: lowest[x,z] = min(y,lowest.get((x,z),y))
        low = min(lowest.values()); sides = _standing_side_halo(roles)
        if axis is not None:
            cross = 2-axis
            sidecols = {q[cross] for q in roles.body}
            longcols = {q[axis] for q in roles.body}
        support,halo,deps = set(),set(),set(roles.owners)
        def refuse(kind,q): return PhaseProof(TerrainFit.UNKNOWN,frozenset(deps),(kind,q))
        for q in sorted(roles.owners):
            self.charge()
            if _dry_primary(self.rows.get(q),_dry_states()) != _SAND: continue
            if q in roles.body: return refuse("body",q)
            chain = self.chain(q)
            if chain is None: return refuse("chain",q)
            deps.update(chain)
            if q in roles.support: support.add(q); continue
            # Existing grounded/low halo roles stay unchanged. Only generated
            # cardinal vertical phases can qualify their own exterior cells.
            if not _backed_halo_owner(q,low,sides):
                if axis is None: return refuse("halo",q)
                if q[1]+1 <= lowest.get((q[0],q[2]),-999) or len(sidecols)==1 and q[cross] not in sidecols:
                    pass
                elif q[cross] in sidecols and (q[axis]<min(longcols) or q[axis]>max(longcols)):
                    anchor = self.anchor(q)
                    if anchor is None: return refuse("anchor",q)
                    deps.update(anchor)
                else: return refuse("halo",q)
            halo.add(q)
        backing = (SandBacking(frozenset(support),frozenset(halo),frozenset(deps),
                               frozenset((q,_SAND) for q in halo)) if support or halo else None)
        unknown = set()
        fit = fit_roles(roles,self.rows,dry_body=dry_body,_sand_backing=backing,_unproven=unknown)
        q = min(unknown) if unknown else None
        return PhaseProof(fit,frozenset(deps),None if fit is TerrainFit.CLEAR else
                          ("body" if q in roles.body else "support" if q in roles.support else "halo",q))

    def standing(self,a,b): return self.prove_phase(standing_box(a,b)).fit

    def rise(self,a,b):
        return self.prove_phase(rise_envelope(a,b),frozenset((a,b)),0 if a[0]!=b[0] else 2).fit

    def drop(self,a,b,c):
        axis = 0 if a[0]!=b[0] else 2
        states = [self.prove_phase(role,dry,axis).fit for role,dry in drop_role_specs(a,b,c)]
        return (TerrainFit.UNKNOWN if TerrainFit.UNKNOWN in states else
                TerrainFit.BLOCKED if TerrainFit.BLOCKED in states else TerrainFit.CLEAR)
