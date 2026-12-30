"""Register bounded falling-block reads and track their dependencies during search."""

from dataclasses import dataclass, field
from itertools import pairwise
from typing import Callable

from ._navigation_terrain import (
    Cell, Rows, TerrainRoles, RegisteredHalo, TerrainFit, fit_roles, section_group, signed_section, standing_box,
    _SAND, _SAND_BACKING_CAPS, _dry_primary, _dry_states, _ordinary_cube, _stable_backing_floor,
    _standing_side_halo, _backed_halo_owner, UnprovedSand, prove_sand_backing, prove_rise_support,
)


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
