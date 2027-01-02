"""Model candidate terrain edits, passage states, and cross-window proofs without mutating live blocks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Generator
from copy import copy
from dataclasses import dataclass, replace
from fractions import Fraction

from .simulation import _is_dry_ledge_drop, _runout
from .block_raycast import (
    trace_mining_face,
)
from .block_data import BlockObservation, _ORDINARY_STATE_FREE_DRY_VEGETATION
from .block_view import BlockState, BlockView
from .terrain import Terrain
from ._water_terrain import _WaterShore
from ._parkour_motion import _parkour_lane
from .passages import _passage_hit, _read_passage

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ._navigation_graph import _StandingGraph
from .navigation import (
    BlockPlacementGoal, Cell, NavigationEdit, NavigationPassage, Point, _LADDER_STRIDE,
)
from ._navigation_goals import (
    PlacementProbe, _block_placement_probe, _is_lower_slab_lane,
    _ladder_descent_geometry, _tower_column, _tower_top_probe,
    _water_crossing_span,
)


@dataclass(frozen=True, slots=True, order=True)
class _RouteRank:
    """Only a better route can replace a recorded arrival at the same state."""

    cost: Fraction
    openings: int = 0
    height_changes: int = 0
    bends: int = 0

    def walk(self, candidate, graph, dy, source, dest, previous):
        """Break ties on final approaches without redirecting partial exits."""
        changes = self.height_changes + int(dy != 0 and graph.rules.preserve_ordinary_route)
        bends = self.bends
        if not dy and previous and previous[1] == source[1] and graph.rules.prefer_feasible_ordinary:
            bends += (source[0] - previous[0], source[2] - previous[2]) != (dest[0] - source[0], dest[2] - source[2])
        return _RouteRank(candidate, self.openings, changes, bends)


@dataclass(frozen=True, slots=True)
class _EditState:
    """Break history and final placements. Blocks placed by this path cannot be dug again."""

    dug: frozenset[Cell] = frozenset()
    placed: frozenset[tuple[Cell, int]] = frozenset()
    opened: frozenset[tuple[Cell, int]] = frozenset()
    dig_count: int = 0


_NO_EDITS = _EditState()


@dataclass(frozen=True, slots=True)
class _WindowHandoff:
    stance: Cell
    next_cell: Cell
    remaining_nodes: int
    prefix_cost: Fraction
    before_edit: bool
    detour: bool = False


@dataclass(frozen=True, slots=True)
class _TerrainFrontier:
    nodes: tuple[Cell, ...]
    cost: Fraction
    sections: frozenset[tuple[int, int, int]]
    exit_to: Cell | None = None
    observation_only: bool = False
    clipped_observation: bool = False


class _EditedBlockView(BlockView):
    """Apply conditional effects only to the read side of the standing graph."""

    def __init__(self, source: BlockView, edits: _EditState, supports: tuple[tuple[BlockState, int], ...] | None):
        self.terrain = Terrain(self)
        self._source = source
        self._edits = edits
        available = {state.runtime_id: state for state, _ in supports or ()}
        self._placed = {cell: available[runtime_id] for cell, runtime_id in edits.placed}
        self.dimension_id = source.dimension_id
        self.hashed_runtime_ids = source.hashed_runtime_ids
        self._protocol = source._protocol
        self._custom_blocks = source._custom_blocks
        self._opened = dict(edits.opened)

    @classmethod
    def with_support(cls, source: BlockView, cell: Cell, name: str):
        """Project one stable, full-cube family into known dry air."""
        if source.air(cell) is not True or source.air(cell, layer=1) is not True:
            return None
        state = source._navigation_support_state(name, ordinary_friction=True)
        if state is None:
            return None
        return cls(source, _EditState(placed=frozenset({(cell, state.runtime_id)})), ((state, 1),))

    @property
    def _navigation_revision(self):
        return self._source._navigation_revision

    @property
    def _survival_touch(self) -> bool:
        return self._source._survival_touch

    @property
    def ordinary_mining_selection_range(self) -> float:
        return self._source.ordinary_mining_selection_range

    @property
    def ordinary_placement_selection_range(self) -> float:
        return self._source.ordinary_placement_selection_range

    @property
    def ordinary_block_use_selection_range(self) -> float:
        return self._source.ordinary_block_use_selection_range

    def _use_position_in_range(self, eye, position) -> bool:
        return self._source._use_position_in_range(eye, position)

    def _can_read_block_state(self) -> bool:
        # A hypothetical view has no transport of its own. Keep the original
        # session's protocol and verified vanilla palette authority.
        return self._source._can_read_block_state()

    def observed_block(self, position, *, layer=0):
        if layer == 0:
            if position in self._opened:
                return BlockObservation(position, self._opened[position], layer, False)
            # A checked placement can fill a previously cleared cell. The
            # break still counts against the path's mining allowance.
            if (placed := self._placed.get(position)) is not None:
                return BlockObservation(position, placed.runtime_id, layer, False)
            if position in self._edits.dug:
                return BlockObservation(position, None, layer, True)
        return self._source.observed_block(position, layer=layer)

    def _cache_navigation_blocks(self):
        return self._source._cache_navigation_blocks()

    def _observation_light(self, observation):
        pos = observation.position
        if observation.layer == 0 and (pos in self._opened or pos in self._placed or pos in self._edits.dug):
            return None, None
        return self._source._observation_light(observation)


class GraphEdits:
    def _straighten_flat_dogleg_steps(
        self, nodes: tuple[Cell, ...],
        expired: Callable[[], bool] | None, should_pause: Callable[[], bool] | None, expanded: int,
    ) -> Generator[int, None, tuple[Cell, ...]]:
        for i, (a, b, c, d, e) in enumerate(zip(nodes, nodes[1:], nodes[2:], nodes[3:], nodes[4:])):
            if should_pause is not None and should_pause():
                yield expanded
            if expired is not None and expired():
                break
            if not a[1] == b[1] == c[1] == d[1] == e[1]:
                continue
            first = (b[0] - a[0], b[2] - a[2])
            second = (c[0] - b[0], c[2] - b[2])
            if (sum(map(abs, first)) != 1 or sum(map(abs, second)) != 1
                    or first[0] * second[0] + first[1] * second[1]):
                continue
            third = (d[0] - c[0], d[2] - c[2])
            fourth = (e[0] - d[0], e[2] - d[2])
            if third == first and fourth == second:
                # XYXY and XXYY have the same four walk edges, but the latter can cruise.
                elbow = (b[0] + first[0], b[1], b[2] + first[1])
                if (self.in_bounds(elbow) and all(map(self.blocks.terrain.cruise_stance, (a, b, c, d, e, elbow)))
                        and self.edge(b, elbow) is True and self.edge(elbow, d) is True):
                    return nodes[:i + 2] + (elbow,) + nodes[i + 3:]
            elif (fourth == first and _is_lower_slab_lane(c, d)
                  and third[0] * first[0] + third[1] * first[1] > 0):
                if i + 5 < len(nodes):
                    f = nodes[i + 5]
                    following = (f[0] - e[0], f[2] - e[2])
                    if following[0] * first[0] + following[1] * first[1] > 0 and not (
                            following[0] * second[0] + following[1] * second[1]):
                        continue  # Moving the turn would only add it back at the join.
                # Keep the slab span and its straight runout, but move the sideways step after them.
                bank = (d[0] - second[0], d[1], d[2] - second[1])
                runout = (e[0] - second[0], e[1], e[2] - second[1])
                if (all(self.in_bounds(cell) and self.blocks.terrain.cruise_stance(cell) for cell in (b, bank, runout, e))
                        and self.edge(b, bank) is True and self.edge(bank, runout) is True
                        and self.edge(runout, e) is True):
                    return nodes[:i + 2] + (bank, runout) + nodes[i + 4:]
        return nodes

    def _window_clips_edge(self, source: Cell, destination: Cell, dx: int, dz: int) -> bool:
        # Some edges need room beyond the landing.
        if not self._min_y <= destination[1] <= self._max_y:
            return False
        if not self.in_bounds(destination):
            return True
        if self.uses_tread(source, destination):
            return False
        if (self.allow_parkour and (lane := _parkour_lane(source, destination)) is not None
                and not self.in_bounds(lane[-1]) and self.parkour_edge(source, destination, bounded=False) is not False):
            return True
        x, y, z = destination
        descent = _ladder_descent_geometry(source, destination)
        if (descent is not None and not self.in_bounds(descent.at(-_LADDER_STRIDE, y))
                and self.ladder_edge(source, destination, bounded=False) is not False):
            return True
        if (span := _water_crossing_span(source, destination)) is not None:
            if (self._water_shore(source, destination, span) is False
                    and isinstance(self._water_shore(source, destination, span, bounded=False),
                                   _WaterShore)):
                return True
        if _is_dry_ledge_drop(source, destination):
            extra = 2
        elif source[1] - y == 1:
            extra = 1
        else:
            return False
        return not self.in_bounds((x + dx * extra, y, z + dz * extra))

    def _window_handoff_open(
        self, source: Cell, destination: Cell, dx: int, dz: int, *,
        next_window: "_StandingGraph | None" = None, **edge_options,
    ) -> bool:
        if (not self._window_clips_edge(source, destination, dx, dz)
                or self.edge(source, destination, **edge_options) is not False
                or self.edge(source, destination, bounded=False, **edge_options) is not True):
            return False
        if next_window is None:
            next_window = self._with_origin(source)
        return next_window.edge(source, destination, **edge_options) is True

    def _with_origin(self, origin: Cell) -> "_StandingGraph":
        graph = copy(self)
        graph.origin = origin
        return graph

    def _for_edit_pass(self) -> "_StandingGraph":
        """Retain straight runway checks. Momentum chains require the observed graph."""
        if not self.allow_parkour:
            return self
        graph = copy(self)
        graph._parkour_chains = None
        return graph

    def _with_edits(self, edits: _EditState, support: tuple[tuple[BlockState, int], ...] | None) -> "_StandingGraph":
        if edits == _NO_EDITS:
            return self
        graph = copy(self)
        graph.blocks = _EditedBlockView(self.blocks, edits, support)
        return graph

    def _supports_to_place(self, placement_materials) -> tuple[tuple[BlockState, int], ...]:
        if (self.blocks._protocol != 2225
                and not (self.blocks._protocol in (2193, 2259) and self.blocks._can_read_block_state())):
            return ()
        names = self.rules.support_blocks
        explicit = isinstance(self.rules.support_block, str)
        supports = []
        for block, count in placement_materials:
            if count <= 0 or names is not None and block not in names:
                continue
            # An automatically selected support must not power surrounding blocks.
            if not explicit and block == "minecraft:redstone_block":
                continue
            support = self.blocks._navigation_support_state(block, ordinary_friction=not explicit)
            if support is not None:
                supports.append((support, count))
        return tuple(supports)

    def _clearance_digs(self, blocks, source, edits, clearance, can_dig, *, headroom=None):
        """Collect authorized breaks, counting linked block parts as one action."""
        confirmed = True
        digs = {}
        placed_cells = {position for position, _ in edits.placed}
        dig_limit = self.rules.max_digs
        dig_materials = self.rules.dig_blocks
        protected = self.rules._resolve_dimensions(blocks.dimension_id).protected_digs if self.rules.protected_digs else ()
        for position, vegetation in clearance:
            # Collision-free plants may still pop when their support is
            # removed. Keep their own break in the authorization check.
            passable_head = (position == headroom and position not in protected
                             and blocks.observed_block_name(position) not in _ORDINARY_STATE_FREE_DRY_VEGETATION
                             and blocks.terrain._ordinary_stance(position) is True)
            clear = blocks.terrain.stance_clearance(position, allow_vegetation=vegetation, headroom=passable_head)
            if clear is not False:
                continue
            target = blocks._navigation_dig_target(position)
            if can_dig is None or target is None:
                return None
            material, parts = target
            affected = tuple(part.position for part in parts)
            edit = NavigationEdit("dig", source, affected[0], material.name)
            if edit in digs:
                continue
            extra = tuple(blocks.air(cell, layer=1) for cell in affected)
            if (dig_limit is not None and edits.dig_count + len(digs) >= dig_limit or False in extra
                    or any(cell in protected or cell in placed_cells for cell in affected)):
                return None
            # Equipment eligibility is independent of the secondary layer checked here.
            if dig_materials is not None and material.name not in dig_materials or not can_dig(edit.position):
                return None
            confirmed &= all(extra)
            digs[edit] = affected
        return digs, confirmed

    def _order_digs(self, edits, support, eye, digs):
        """Check flow, falling blocks and visibility after each projected break."""
        confirmed = True
        actions = []
        blocks = self._with_edits(edits, support).blocks
        # A support break can pop the plant above it. Require the plant's
        # own authorized break first, then recheck the support's ray.
        plants = {}
        if len(digs) > 1:
            for edit in digs:
                if edit.block_name in _ORDINARY_STATE_FREE_DRY_VEGETATION:
                    x, y, z = edit.position
                    plants[x, y - 1, z] = edit
        while digs:
            unresolved = None
            for edit, affected in digs.items():
                if plants and any(plants.get(cell) in digs for cell in affected):
                    continue
                safety = tuple(blocks._navigation_dig_clearance(cell) for cell in affected)
                if False in safety:
                    continue
                outline_at = blocks._navigation_door_outline_at if len(affected) > 1 else blocks._outline_at
                hit = trace_mining_face(eye, edit.position, dimension_id=blocks.dimension_id,
                                        max_distance=blocks.ordinary_mining_selection_range, outline_at=outline_at)
                if all(safety) and hit.status == "hit":
                    break
                if hit.status in ("hit", "unknown"):
                    unresolved = edit
            else:
                if unresolved is None:
                    return None
                edit = unresolved
                confirmed = False
            affected = digs.pop(edit)
            actions.append(edit)
            edits = replace(edits, dug=edits.dug.union(affected), dig_count=edits.dig_count + 1)
            blocks = self._with_edits(edits, support).blocks
        return edits, blocks, actions, confirmed

    def _tower_step(self, graph, source, edits, support, place_count, occupied, eye, can_dig):
        x, y, z = source
        above = x, y + 1, z
        blocks = graph.blocks
        # Stationary ordinary placement and jumping onto a freshly placed tower
        # block have different motion/receipt contracts. Keep the latter scoped.
        if (graph.blocks._protocol not in (2193, 2225, 2259) or not graph.allow_gap or not graph.allow_vertical or graph.ascent_jump_boost != 0
                or not graph.in_bounds(above) or len(edits.placed) >= place_count
                or any(occupied((x, height, z)) for height in range(y, y + 4))):
            return None
        if eye is None:
            eye = x + .5, y + 1.62, z + .5
        actions = []
        confirmed = True
        column = _tower_column(blocks, source)
        if column is False:
            if can_dig is None:
                return None
            clearance = (((x, y + 2, z), False), ((x, y + 3, z), False))
            selected = self._clearance_digs(blocks, source, edits, clearance, can_dig)
            if selected is None:
                return None
            digs, known = selected
            if not digs:
                return None
            resolved = self._order_digs(edits, support, eye, digs)
            if resolved is None:
                return None
            edits, blocks, actions, confirmed = resolved
            confirmed &= known
            column = _tower_column(blocks, source)
            if column is False:
                return None
        # Missing clearance or an unresolved ray can identify terrain to
        # request, but only a fully observed column can authorize a jump.
        hit = _tower_top_probe(blocks, source)(eye)
        if hit.status == "miss":
            return None
        confirmed &= column is True and hit.status == "hit"
        used = Counter(runtime_id for _, runtime_id in edits.placed)
        for state, count in support:
            if used[state.runtime_id] >= count:
                continue
            updated = replace(edits, placed=edits.placed | {(source, state.runtime_id)})
            landing = _tower_column(self._with_edits(updated, support).blocks, source, placed=True)
            if landing is False:
                continue
            actions.append(NavigationEdit("place", source, source, state.name))
            return updated, tuple(actions), confirmed and landing is True
        return None

    def _edit_step(self, *args, expected=(), **kwargs):
        proposal = self._prepare_edit(*args, **kwargs)
        if proposal is not None and proposal.foundation_probe is not None:
            index = len(proposal.digs)
            if index < len(expected) and expected[index].position != proposal.placements[0][0]:
                proposal = proposal.with_foundation()
        return None if proposal is None else proposal.resolve()

    def _prepare_edit(
        self, graph: "_StandingGraph", source: Cell, destination: Cell, edits: _EditState,
        support: tuple[tuple[BlockState, int], ...], eye: Point | None,
        can_dig: Callable[[Cell], bool] | None, place_count: int,
        ascent_start: tuple[Point, tuple[float, float]] | None, occupied: PlacementProbe,
        *, clear_runout: bool = False,
    ) -> _EditProposal | None:
        sx, sy, sz = source
        x, y, z = destination
        rising = y == sy + 1
        descending = y == sy - 1
        if not graph.in_bounds(destination) or (y != sy and not graph.allow_vertical):
            return None
        blocks = graph.blocks
        floor = (x, y - 1, z)
        source_floor = (sx, sy - 1, sz)
        stance_evidence = [
            (blocks.terrain._ordinary_stance(source) if rising
             else blocks.terrain.flat_stance(source, allow_vegetation=descending)),
            blocks.air(source_floor, layer=1),
            blocks.air(floor, layer=1),
        ]
        clearance = [(destination, not rising and not descending), ((x, y + 1, z), False)]
        if descending:
            # The descent crosses the lower column at the upper standing height.
            clearance.append(((x, y + 2, z), False))
            buffer = _runout(source, destination)
            bx, by, bz = buffer
            stance_evidence.append(blocks.air((bx, by - 1, bz), layer=1))
            if clear_runout:
                if not graph.in_bounds(buffer):
                    return None
                feet = blocks.observed_block_state(buffer)
                fern = feet is not None and feet.name == "minecraft:fern"
                clearance.extend(((buffer, fern), ((bx, by + 1, bz), False), ((bx, by + 2, bz), False)))
        if False in stance_evidence:
            return None
        confirmed = all(stance_evidence)
        if eye is None:
            eye = (sx + 0.5, sy + 1.62, sz + 0.5)
        if rising:
            clearance.extend((((sx, sy + 2, sz), False), ((sx, sy + 3, sz), False)))
            ceiling = (x, y + 2, z)
            if blocks.terrain.ascent_low_roof(ceiling) is not True:
                clearance.append((ceiling, False))
        # Match the landing's standing clearance. A known empty shape at
        # head height needs no break. The projected edge still checks the jump.
        selected = self._clearance_digs(blocks, source, edits, clearance, can_dig,
                                        headroom=(x, y + 1, z) if rising else None)
        if selected is None:
            return None
        digs, known = selected
        confirmed &= known

        placements = ()
        foundation_probe = None
        if not descending and blocks._stance_support(floor) is False:
            remaining = place_count - len(edits.placed)
            if not support or remaining < 1 or blocks.air(floor) is not True or occupied(floor):
                return None
            counts = Counter(runtime_id for _, runtime_id in edits.placed)
            material = next((state for state, count in support if counts[state.runtime_id] < count), None)
            if material is None:
                return None
            placements = ((floor, material),)
            if rising and remaining >= 2:
                foundation_probe = occupied
        if not digs and not placements:
            return None

        return _EditProposal(self, source, destination, edits, support, eye, ascent_start,
                             tuple(digs.items()), placements, confirmed, foundation_probe)

    def _passage_step(self, graph, source, destination, edits, support, eye, ascent_start):
        if not self.in_bounds(destination):
            return None
        passage = _read_passage(graph.blocks, destination)
        if passage is None or passage.opened:
            return None
        axis = passage.travel_axis
        if source[2 - axis] != destination[2 - axis] or source[axis] == destination[axis]:
            return None
        if eye is None:
            x, y, z = source
            eye = (x + .5, y + 1.62, z + .5)
        pressure = graph.pressure_passage(source, destination) is not None
        hit = None
        if not pressure:
            if not graph.passage_click_allowed(destination):
                return None
            hit = _passage_hit(graph.blocks, destination, passage, eye, include_unknown=True)
            if hit is None:
                return None
        updated = replace(edits, opened=edits.opened | {(destination, passage.toggled_id)})
        opened_graph = self._with_edits(updated, support)
        edge = opened_graph.edge(source, destination, ascent_start=ascent_start)
        if edge is False:
            return None
        if pressure:
            runout = tuple(2 * b - a for a, b in zip(source, destination, strict=True))
            exit_edge = opened_graph.edge(destination, runout, bounded=False)
            if exit_edge is False:
                return None
            confirmed = edge is True and exit_edge is True
        else:
            confirmed = edge is True and hit.status == "hit"
        return updated, NavigationPassage(source, destination, passage.parts), confirmed

    def passage_edge_current(self, action, eye, ascent_start):
        step = self._passage_step(self, action.stance, action.position, _NO_EDITS, None, eye, ascent_start)
        return step is not None and step[2] and step[1] == action


@dataclass(frozen=True, slots=True)
class _EditProposal:
    """Exact edit counts and resulting terrain, pending collision and ordered rays."""

    window: _StandingGraph
    source: Cell
    destination: Cell
    before: _EditState
    support: tuple[tuple[BlockState, int], ...]
    eye: Point
    ascent_start: tuple[Point, tuple[float, float]] | None
    digs: tuple[tuple[NavigationEdit, tuple[Cell, ...]], ...]
    placements: tuple[tuple[Cell, BlockState], ...]
    confirmed: bool
    foundation_probe: PlacementProbe | None

    def with_foundation(self) -> _EditProposal | None:
        """Reserve a base and a step in inventory order as a separate terrain state."""
        if self.foundation_probe is None:
            return None
        (floor, first), = self.placements
        x, y, z = floor
        base = x, y - 1, z
        blocks = self.window._with_edits(self.before, self.support).blocks
        if (blocks.air(base) is not True
                or blocks.air(base, layer=1) is not True or self.foundation_probe(base)):
            return None
        counts = Counter(runtime_id for _, runtime_id in self.before.placed)
        counts[first.runtime_id] += 1
        second = next((state for state, count in self.support if counts[state.runtime_id] < count), None)
        if second is None:
            return None
        return replace(self, placements=((base, first), (floor, second)), foundation_probe=None)

    def resulting_state(self) -> _EditState:
        # Share the parent's immutable sets while queued. Only a competitive
        # proposal needs a new terrain state for dominance and collision.
        placed, dug = self.before.placed, self.before.dug
        if self.placements:
            placed = placed.union((cell, state.runtime_id) for cell, state in self.placements)
        if self.digs:
            dug = dug.union(*(cells for _, cells in self.digs))
        return replace(self.before, placed=placed, dug=dug, dig_count=self.before.dig_count + len(self.digs))

    def resolve(self, completed=None) -> tuple[_EditState, tuple[NavigationEdit, ...], bool] | None:
        source, destination, eye = self.source, self.destination, self.eye
        edits, support = self.before, self.support
        if completed is None:
            completed = self.resulting_state()
        ascent_start, confirmed = self.ascent_start, self.confirmed
        digs = dict(self.digs)
        edge = self.window._with_edits(completed, support).edge(source, destination, ascent_start=ascent_start)
        if edge is False:
            return None

        resolved = self.window._order_digs(edits, support, eye, digs)
        if resolved is None:
            return None
        edits, blocks, actions, known = resolved
        confirmed &= known
        for index, (cell, material) in enumerate(self.placements):
            probe = _block_placement_probe(BlockPlacementGoal(cell), blocks)
            if probe is None:
                return None
            hit = probe(eye)
            if hit.status == "miss":
                return None
            confirmed &= hit.status == "hit"
            actions.append(NavigationEdit("place", source, cell, material.name))
            if index + 1 < len(self.placements):
                edits = replace(edits, placed=edits.placed | {(cell, material.runtime_id)})
                blocks = self.window._with_edits(edits, support).blocks
        return completed, tuple(actions), confirmed and edge is True
