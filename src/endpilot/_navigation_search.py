"""One resumable plan across verified, edited and optimistic search passes."""

from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from types import SimpleNamespace
from ._route_contracts import _NavigationEditResources
from ._route_motion import _block_column
from ._parkour_motion import (
    _PARKOUR_FLIGHT_LIMIT,
    _PARKOUR_RUNUP_LIMIT,
    _parkour_first_contacts,
    _parkour_launch_yaws,
    _parkour_runway_coast,
    _parkour_second_launch,
    _ParkourChainInput,
    _ParkourChainPose,
)
from ._navigation_goals import _ParkourChain
from .simulation import (
    _STONE_DROP_HEIGHTS,
    _AIR_FRICTION,
    _GROUND_FRICTION,
    _manual_acceleration,
)

from heapq import heappop, heappush
from itertools import pairwise
import math

from .stair_motion import Surface, is_stair_ascent
from .blocks import (
    Blocks,
)

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ._navigation_graph import _StandingGraph
from .navigation import (
    AllGoal, AnyGoal, BlockFaceGoal, BlockInteractionGoal, BoxGoal, Cell, EntityNearGoal, FootGoal, NavigationEdit,
    NavigationPassage, NavigationPlan, NearGoal, NearXZGoal, Point, XZGoal, YGoal, _CellGoal, _ENTRY_STEPS, _HORIZONTAL_STEPS, _LADDER_STRIDE,
    _LOWER_SLAB_STRIDES, _PARKOUR_VERTICAL_COST, _WATER_SPANS, _constrained_click, _singleton_goal,
)
from ._navigation_expansion import (
    SearchPass,
)
from ._navigation_edits import (
    _NO_EDITS, _TerrainFrontier, _WindowHandoff,
)
from ._navigation_goals import (
    PlacementProbe, _block_face_cells,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchLaunch:
    placements: PlacementProbe
    used_ascents: set[tuple[Cell, Cell]] | frozenset[tuple[Cell, Cell]] = frozenset()
    start_eye: Point | None = None
    entry_edge: Callable[[Cell], bool | None] | None = None
    offset_tread: bool = False
    ordinary_start: Callable | None = None
    supported_drop_start: Callable | None = None
    ascent_start: tuple[Point, tuple[float, float]] | None = None
    start_visibility_standing: Callable[[], bool] | None = None
    defer_walk_edge: Callable[['_StandingGraph', Cell, Cell], bool] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchWindow:
    window_origins: set[Cell] | frozenset[Cell] | None = None
    handoffs: list[_WindowHandoff] | None = None
    preferred_handoffs: tuple[Cell, ...] = ()
    detour: bool = False
    require_edit: bool = True
    accept_terrain: Callable[[_TerrainFrontier], bool] | None = None
    follow_partial: list[NavigationPlan] | None = None


class _OrdinaryPlanEdgeMemo:
    """Definite non-entry geometry within one read-only plan and terrain collector."""

    def __init__(self, graph):
        self.graph = graph
        self._reads = None
        self._revision = None
        self._edges = {}

    def edge(self, source, destination):
        blocks = self.graph.blocks
        reads = blocks._collect_navigation_reads
        revision = blocks._navigation_revision
        if reads is not self._reads or revision != self._revision:
            self._edges.clear()
            self._reads, self._revision = reads, revision
        # The first computation must record actual dependencies in the same
        # collector. Missing sections have their own per-probe observations;
        # keep those probes (and every uncertain result) on the ordinary path.
        if reads is None or not reads.current or blocks._missing_sections is not None:
            return self.graph.edge(source, destination)
        key = source, destination
        if key in self._edges:
            return self._edges[key]
        result = self.graph.edge(source, destination)
        if result is not None and len(self._edges) < 32768:
            self._edges[key] = result
        return result


@dataclass(frozen=True, slots=True)
class _GoalBounds:
    """Separate window admission from admissible search hints.

    A required foot or face constraint can tighten cost estimates without
    excluding a window or committing to an interaction face.
    """

    goal_xz: tuple[int, int] | None
    heuristic_xz: tuple[int, int] | None
    face_cells: tuple[Cell, ...]
    near_bound: NearXZGoal | None
    composite_feet: tuple[tuple[int, int], ...]
    required_face_cells: tuple[Cell, ...] = ()
    height: int | None = None
    # Inclusive horizontal enclosure. The actual matcher still checks
    # height, radius and live stance at each candidate.
    columns: tuple[int, int, int, int] | None = None

    @classmethod
    def resolve(cls, graph, destination, point):
        if isinstance(destination, FootGoal):
            goal_xz = (destination.position[0], destination.position[2])
        elif isinstance(destination, XZGoal):
            goal_xz = destination.position
        else:
            goal_xz = None
        heuristic_xz = goal_xz
        # A face goal can match any of the four exact horizontal foot cells.
        # Their geometry and availability are still checked by the goal and
        # edges, including after permitted edits. Do not pick a single face.
        face_cells = tuple(_block_face_cells(destination.position)) if isinstance(destination, BlockFaceGoal) else ()
        near_bound = None
        if graph.rules.max_digs == graph.rules.max_placements == 0 and not graph.allow_water:
            if isinstance(destination, NearXZGoal):
                near_bound = destination
            elif isinstance(destination, (NearGoal, EntityNearGoal)) and point is not None:
                # A 3-D match differs by at most ceil(radius) columns on
                # either axis, including fractional targets and edge poses.
                # Only the cost estimate uses this enclosing square.
                near_bound = NearXZGoal((math.floor(point[0]), math.floor(point[2])), math.ceil(destination.radius))
        if (heuristic_xz is None and isinstance(destination, AllGoal)
                and graph.rules.max_digs == 0 and graph.rules.max_placements == 0
                and not graph.allow_parkour):
            feet = tuple(child.position for child in destination.goals if isinstance(child, FootGoal))
            if len(feet) == 1 and all(isinstance(child, (FootGoal, BlockFaceGoal, BlockInteractionGoal))
                                      for child in destination.goals):
                # The interaction conditions do not remove the exact feet requirement.
                # Keep window/admission decisions based on goal_xz as before.
                heuristic_xz = (feet[0][0], feet[0][2])
        # A disjunction of ordinary exact-foot interactions has the minimum
        # of the existing admissible single-foot bounds. No new assumptions
        # about reachable stances, edits, or target visibility are introduced.
        composite_feet = ()
        if (heuristic_xz is None and isinstance(destination, AnyGoal)
                and graph.rules.max_digs == graph.rules.max_placements == 0
                and not graph.allow_parkour):
            feet = tuple(tuple(child.position for child in alternative.goals
                               if isinstance(child, FootGoal))
                         for alternative in destination.goals if isinstance(alternative, AllGoal)
                         and all(isinstance(child, (FootGoal, BlockFaceGoal, BlockInteractionGoal))
                                 for child in alternative.goals))
            if len(feet) == len(destination.goals) and all(len(f) == 1 for f in feet):
                composite_feet = tuple(dict.fromkeys((f[0][0], f[0][2]) for f in feet))
        # A matching click conjunction still has to stand at a face. Keep
        # those columns out of the bare-face window admission check.
        constraint, _ = _constrained_click(destination)
        required_face_cells = (tuple(_block_face_cells(constraint.position))
                               if isinstance(constraint, BlockFaceGoal) else ())
        height = destination.y if isinstance(destination, YGoal) else None
        if isinstance(destination, FootGoal):
            height = destination.position[1]
        columns = None
        if isinstance(destination, BoxGoal):
            x, _, z = destination.lower
            high_x, _, high_z = destination.upper
            columns = (x, high_x, z, high_z)
        elif near_bound is not None:
            x, z = near_bound.position
            radius = math.floor(near_bound.radius)
            columns = (x - radius, x + radius, z - radius, z + radius)
        return cls(goal_xz, heuristic_xz, face_cells, near_bound, composite_feet, required_face_cells, height, columns)

    def axial_exit(self, origin, radius):
        """Propose an axis only if the entire target lies beyond that window face."""
        if self.goal_xz is not None:
            x, z = self.goal_xz
            bounds = x, x, z, z
        elif self.columns is not None:
            bounds = self.columns
        else:
            return None
        x, _, z = origin
        left, right, near, far = bounds
        dx = (left > x + radius) - (right < x - radius)
        dz = (near > z + radius) - (far < z - radius)
        return (dx, dz) if abs(dx) + abs(dz) == 1 else None

    def estimate_for(self, graph, search_graph, moves, up, down, walk, *, has_entry):
        heuristic_xz, composite_feet = self.heuristic_xz, self.composite_feet
        columns, face_cells = self.columns, self.face_cells or self.required_face_cells
        # Bound horizontal travel with the cheapest cost per block in this search.
        column_unit = cost_per_block = min(cost / stride for _, stride, cost in moves)
        if search_graph.allow_parkour:
            if graph.allow_short_descent or has_entry:
                cost_per_block = min(cost_per_block, (down + walk) / 2)
        elif graph.allow_ladder:
            cost_per_block = min(cost_per_block, up / _LADDER_STRIDE, down / _LADDER_STRIDE)
        # Chebyshev displacement is bounded by the stride of each move,
        # including diagonal entries and side ladder approaches.
        if search_graph.allow_ladder:
            column_unit = min(column_unit, up / _LADDER_STRIDE, down / _LADDER_STRIDE)

        def lower_bound(cell):
            if columns is not None:
                left, right, near, far = columns
                dx = max(left - cell[0], 0, cell[0] - right)
                dz = max(near - cell[2], 0, cell[2] - far)
                if self.near_bound is None:
                    # Minimum of the existing exact-column estimates over
                    # every column in the box, without enumerating its area.
                    return cost_per_block * (dx + dz)
                return column_unit * (dx + dz if graph.rules._ordinary_steps_only else max(dx, dz))
            if face_cells:
                return column_unit * min(max(abs(cell[0] - x), abs(cell[2] - z))
                                         for x, _, z in face_cells)
            if composite_feet:
                return cost_per_block * min(abs(cell[0] - x) + abs(cell[2] - z) for x, z in composite_feet)
            if heuristic_xz is None:
                return 0
            return cost_per_block * (abs(cell[0] - heuristic_xz[0]) + abs(cell[2] - heuristic_xz[1]))

        height = self.height
        if height is None:
            return lower_bound

        def directed_bound(cell):
            # Steps, ladders and multi-block drops pay at least the directed
            # rate per level. The same edge can also advance horizontally.
            delta = height - cell[1]
            horizontal = lower_bound(cell)
            if not delta:
                return horizontal
            return max(horizontal, delta * up if delta > 0 else -delta * down)

        return directed_bound


class StandingSearch:
    """One budget and observation history across all passes of a search."""

    def __init__(self, graph, start, goal, launch: SearchLaunch, resources: _NavigationEditResources,
                 window: SearchWindow, limit, expired, should_pause):
        self.graph, self.start, self.goal = graph, start, goal
        self.launch, self.resources, self.window = launch, resources, window
        self.limit, self.expired, self.should_pause = limit, expired, should_pause
        self.accept_terrain = window.accept_terrain

    def pause(self):
        if self.should_pause is not None and self.should_pause():
            yield self.expanded

    def timed_out(self):
        return self.expired is not None and self.expired()

    def exhausted(self):
        return (self.limit is not None and self.expanded >= self.limit) or self.timed_out()

    def budget_result(self):
        return NavigationPlan(*self.args, "budget", expanded=self.expanded)

    def plans(self) -> Generator[int, None, NavigationPlan]:
        rejected = self.admit()
        if rejected is not None:
            return rejected
        self.price_moves()
        rejected = self.select_passes()
        if rejected is not None:
            return rejected
        for attempt in (self.adjacent_edit, self.feasible_axial_window, self.feasible_ordinary):
            result = yield from attempt()
            if result is not None:
                return result
        # Search verified dry and water edges together before considering edits
        # or routes that need more terrain observations.
        for optimistic, allow_edits in self.searches:
            if not optimistic and self.stance is None:
                continue
            if optimistic and (not self.uncertain or (self.partial is not None and not self.goal_in_window)):
                break

            result = yield from SearchPass(self, optimistic, allow_edits).run()
            if result is not None:
                return result
        if self.partial is not None:
            nodes, cost, passages = self.partial
            return NavigationPlan(*self.args, "partial", nodes, cost=cost, expanded=self.expanded, passages=passages)
        status = "unknown" if self.optimistic_match or self.unresolved_exit else "range_limited" if self.clipped else "unreachable"
        return (yield from self.finish_without_route(status))

    def admit(self):
        self.expanded = 0
        self.args = self.goal.goal, self.graph.rules, self.graph.blocks.dimension_id, self.start
        if not self.graph.in_bounds(self.start):
            return NavigationPlan(*self.args, "unreachable")
        if self.graph.rules._ordinary_steps_only and self.graph._region_step_cost(self.start, self.start) is None:
            return NavigationPlan(*self.args, "unreachable")
        self.tread_start = self.graph.tread_kind(self.start) is not None
        self.actual_feet = None if self.launch.start_eye is None else (self.launch.start_eye[0], self.launch.start_eye[1] - 1.62, self.launch.start_eye[2])
        self.traversal_start = self.actual_feet is not None and self.graph.traversal_pose(self.start, self.actual_feet)
        if self.launch.entry_edge is None and not (self.tread_start or self.traversal_start):
            self.actual_feet = None

        self.stance = self.start_stance()
        if self.stance is False:
            return NavigationPlan(*self.args, "unreachable")
        # Expanding terrain cannot recover an unobserved actor position.
        # A disjunction may still have a fully observed alternative.
        available = self.goal.terrain_goal()
        if available is None:
            return NavigationPlan(*self.args, "unknown")
        self.terrain_goal = available if self.accept_terrain is not None else None

        if (self.stance is None and self.terrain_goal is not None and self.window.window_origins is not None
                and self.graph.rules.search_radius and self.graph._window_metric(self.terrain_goal, start=self.start) is not None):
            if self.exhausted():
                return NavigationPlan(*self.args, "budget")
            # Every route, including an exit to another window, needs the same starting stance.
            self.capture_start_frontier()
            return NavigationPlan(*self.args, "unknown")

        self.ordinary_memo = (_OrdinaryPlanEdgeMemo(self.graph)
                         if (type(self.graph.blocks) is Blocks and isinstance(self.goal.goal, (FootGoal, NearXZGoal))
                             and self.graph.rules.max_digs == self.graph.rules.max_placements == 0
                             and not (self.graph.rules.allow_open_doors or self.graph.rules.open_passages
                                      or self.graph.rules.pressure_passages or self.graph.rules.allow_swimming or self.graph.rules.allow_parkour
                                      or self.graph.allow_water or self.graph.allow_parkour)
                             and not self.resources.editable
                             and self.window.handoffs is None and not self.window.preferred_handoffs and self.window.follow_partial is None)
                         else None)


    def start_stance(self):
        if self.launch.entry_edge is not None:
            return self.launch.entry_edge(self.start)
        if self.actual_feet is not None and (self.tread_start or self.traversal_start):
            height = (Surface.TRAVERSAL if self.traversal_start else Surface.TREAD).footing(self.graph.blocks, self.actual_feet)
            return None if height is None else height is not False
        return self.graph.walk_stance(self.start)

    def capture_start_frontier(self):
        # Re-probe under tracking. Only actually missing sections justify a request.
        with self.graph.blocks._track_missing_sections() as missing:
            self.start_stance()
        return bool(missing and self.accept_terrain(
            _TerrainFrontier((self.start,), Fraction(0), frozenset(missing))))

    def price_moves(self):
        self.down = Fraction(self.graph.rules.costs.down)
        self.up = Fraction(self.graph.rules.costs.up)
        self.walk = Fraction(self.graph.rules.costs.walk)
        self.steps = [(0, 1, self.walk), (1, 1, self.up), (-1, 1, self.down)]
        self.entry_steps = tuple(self.steps)
        if self.graph.allow_gap:
            self.steps.append((0, 2, 2 * self.walk))
            self.entry_steps += ((0, 2, 2 * self.walk),)
        self.diagonal_drop = ((-1, 1, self.down + self.walk),)
        self.diagonal_entry_steps = ((0, 1, 2 * self.walk),) + self.diagonal_drop
        if self.launch.offset_tread:
            self.diagonal_entry_steps += ((1, 1, self.up + self.walk),)
        self.directions = _ENTRY_STEPS if self.graph.allow_short_descent else _HORIZONTAL_STEPS

        if self.graph.allow_lower_slab_lane:
            self.steps.extend((0, span, span * self.walk) for span in _LOWER_SLAB_STRIDES)
        if self.graph.allow_stone_ledge_drop:
            self.steps.extend((-height, 1, height * self.down) for height in _STONE_DROP_HEIGHTS)
        if self.graph.allow_gap and self.graph.allow_vertical:
            self.steps.append((1, 2, max(2 * self.walk, self.walk + self.up)))
            self.steps.append((2, 3, max(3 * self.walk, self.walk + 2 * self.up)))
            self.steps.append((-2, 3, max(3 * self.walk, self.walk + 2 * self.down)))
            self.steps.append((-1, 2, max(2 * self.walk, self.walk + self.down)))
        self.uncertain = self.stance is None
        self.water_steps = self.steps + [(0, span, span * self.walk) for span in _WATER_SPANS]



    def select_passes(self):
        self.destination = _singleton_goal(self.goal.goal)
        self.goal_bounds = _GoalBounds.resolve(self.graph, self.destination, self.goal.point)
        goal_xz, face_cells = self.goal_bounds.goal_xz, self.goal_bounds.face_cells
        self.near_bound = self.goal_bounds.near_bound if isinstance(self.destination, NearXZGoal) else None
        self.required_foot = self.goal.required_foot() if self.window.window_origins is not None else None
        self.prove_across_windows = self.window.handoffs is not None
        self.follow_point = (self.goal.point if self.window.follow_partial is not None and isinstance(self.goal.goal, EntityNearGoal)
                        and not self.prove_across_windows and self.stance is True else None)
        # Ordinary plans search for edits within their current window.
        self.goal_in_window = self.prove_across_windows or (
            (self.required_foot is None or self.graph.in_bounds(self.required_foot))
            and (goal_xz is None or self.graph._in_horizontal_bounds((goal_xz[0], self.start[1], goal_xz[1])))
            and (not face_cells or any(map(self.graph.in_bounds, face_cells)))
        )
        if self.window.window_origins is not None and self.follow_point is not None:
            self.goal_in_window = self.graph._follow_window_intersects(self.follow_point, self.goal.goal.radius)
        self.support = self.graph._supports_to_place(self.resources.placement_materials) if self.goal_in_window else ()
        self.place_count = sum(count for _, count in self.support)
        if self.graph.rules.max_placements is not None:
            self.place_count = min(self.place_count, self.graph.rules.max_placements)
        self.dig_enabled = self.resources.can_dig is not None and self.graph.rules.max_digs != 0 and self.graph.rules.dig_blocks != ()
        self.can_edit = self.goal_in_window and (self.place_count > 0 or self.dig_enabled)
        self.pressure_doors = ({door for _, door in self.graph.rules.pressure_passages if door not in self.graph.rules.excluded_passages}
                          if self.graph.allow_door else set())
        self.can_use_passages = self.graph.allow_door and bool(self.graph.rules.allow_open_doors or self.graph.rules.open_passages or self.pressure_doors)
        self.edit_costs = {"dig": Fraction(self.graph.rules.costs.dig), "place": Fraction(self.graph.rules.costs.place)} if self.can_edit else {}
        self.water = self.graph.allow_water
        self.searches = [(False, False)]
        if self.can_edit:
            self.searches.append((False, True))
        self.searches.append((True, self.can_edit))
        self.proof_metric = self.proof_start_distance = None
        self.preferred_exits = None
        if self.prove_across_windows:
            assert self.window.window_origins is not None
            # Detour proof is strictly verified, with no hypothetical edits
            # or passages. It shares the existing proof's total search budget.
            if self.window.detour and (self.can_edit or self.can_use_passages or self.water or self.window.require_edit):
                return NavigationPlan(*self.args, "unreachable")
            self.proof_metric = self.graph._window_metric(self.goal, start=self.start)
            if ((self.window.require_edit and not self.can_edit) or self.stance is not True
                    or self.proof_metric is None or not self.graph.rules.search_radius):
                return NavigationPlan(*self.args, "unreachable")
            self.proof_start_distance = self.proof_metric(self.start)
            if self.window.preferred_handoffs:
                self.preferred_exits = dict(zip((self.graph.origin, *self.window.preferred_handoffs[:-1]), self.window.preferred_handoffs, strict=True))
            self.searches = [(False, True)]
        self.origin_distance = self.distance_to_goal = None
        self.partial = None
        self.clipped = self.unresolved_exit = self.foot_unmatched = self.optimistic_match = False
        self.confirmed = frozenset()
        self.follow_search = None


    def walk_edge(self, graph, source, destination, *, first, bounded=True):
        if self.graph.rules._ordinary_steps_only and graph._region_step_cost(source, destination) is None:
            return False
        tread_origin = None
        if first and bounded and not graph.in_bounds(destination):
            return False
        if first and self.launch.offset_tread and self.launch.entry_edge is not None:
            # Its actual footprint defines entry, including an adjacent diagonal tread.
            return self.launch.entry_edge(destination)
        if first and self.traversal_start and self.launch.entry_edge is None:
            if (abs(source[1] - destination[1]) > 1
                    or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1
                    or graph.is_door(destination)
                    or any(plate == destination for plate, _ in graph.rules.pressure_passages)):
                return False
            # An observed contact may stand across the edge of this cell. Its center
            # cannot authorize a departure towards some other standing cell.
            return graph.traversal_edge(source, destination, feet=self.actual_feet)
        if first:
            if self.actual_feet is not None:
                traversal = graph.uses_traversal(source, destination)
                if traversal or graph.uses_tread(source, destination):
                    footing = (Surface.TRAVERSAL if traversal else Surface.TREAD).footing
                    height = footing(graph.blocks, self.actual_feet)
                    if height is None or height is False:
                        return height
                    tread_origin = self.actual_feet[0], height, self.actual_feet[2]
            if tread_origin is None and self.launch.entry_edge is not None:
                return self.launch.entry_edge(destination)
        if self.ordinary_memo is not None and graph is self.graph and not first and bounded:
            result = self.ordinary_memo.edge(source, destination)
        else:
            result = graph.edge(source, destination, bounded=bounded, ascent_start=self.launch.ascent_start if first else None,
                                tread_origin=tread_origin, ordinary_start=self.launch.ordinary_start if first else None)
        if result is None and first and self.launch.supported_drop_start is not None:
            # Search the same actual dry launch used by the live drop executor;
            # a centered hypothetical pose cannot permit the first descent.
            start = self.launch.supported_drop_start(source, destination)
            if graph.supported_drop_candidate(source, destination, start, bounded=bounded):
                result = True
        if result is True and self.launch.defer_walk_edge is not None and self.launch.defer_walk_edge(graph, source, destination):
            return None
        return result


    def route_to(self, state, previous, *, using_states=False, edits_by_arrival=None, ranks=None):
        path = []
        actions = []
        while state is not None:
            yield from self.pause()
            path.append(state[0] if using_states else state)
            if edits_by_arrival and state in edits_by_arrival:
                actions.extend(reversed(edits_by_arrival[state]))
            predecessor = previous[state]
            if self.window.handoffs is not None and predecessor is not None and state[2] != predecessor[2]:
                self.window.handoffs.append(_WindowHandoff(predecessor[0], state[0], len(path), ranks[predecessor].cost,
                                              not (predecessor[1].dug or predecessor[1].placed), self.window.detour))
            state = predecessor
        if self.window.handoffs is not None:
            self.window.handoffs.reverse()
        nodes = tuple(reversed(path))
        if (not self.graph.rules._ordinary_steps_only and self.launch.entry_edge is None and not actions and not self.window.handoffs
                and self.graph.allow_gap and len(nodes) >= 5):
            nodes = yield from self.graph._straighten_flat_dogleg_steps(nodes, self.expired,
                                                                 self.should_pause, self.expanded)
        ordered = tuple(reversed(actions))
        return (nodes, tuple(action for action in ordered if isinstance(action, NavigationEdit)),
                tuple(action for action in ordered if isinstance(action, NavigationPassage)))


    def read_face_targets(self, state, cell):
        if (isinstance(state.goal, BlockFaceGoal) and state.block_exists is None
                and cell in _block_face_cells(state.goal.position)):
            self.graph.blocks.observed_block(state.goal.position)
        for child in state.children:
            self.read_face_targets(child, cell)


    def finish_without_route(self, status):
        result = NavigationPlan(*self.args, status, expanded=self.expanded)
        if self.follow_search is None or self.partial is not None:
            return result
        start_feet = ((self.launch.start_eye[0], self.launch.start_eye[1] - 1.62, self.launch.start_eye[2]) if self.launch.start_eye is not None
                      else self.graph._follow_stop_feet(self.start))
        if start_feet is None:
            return result
        start_distance = math.dist(start_feet, self.follow_point)
        search_graph, ranks, previous, using_states, edits_by_arrival = self.follow_search
        best = best_state = None
        for state, rank in ranks.items():
            yield from self.pause()
            if self.timed_out():
                return self.budget_result()
            cell, edits, _ = state if using_states else (state, _NO_EDITS, self.graph.origin)
            if cell == self.start:
                continue
            graph = search_graph._with_edits(edits, self.support) if using_states else search_graph
            stop = graph._follow_stop_feet(cell)
            if stop is None:
                continue
            distance = math.dist(stop, self.follow_point)
            key = distance, rank.cost
            if distance < start_distance and (best is None or key < best):
                best, best_state = key, state
        if best_state is not None:
            nodes, _, passages = yield from self.route_to(best_state, previous, using_states=using_states,
                                                     edits_by_arrival=edits_by_arrival)
            if self.timed_out():
                return self.budget_result()
            _, cost = best
            self.window.follow_partial.append(NavigationPlan(*self.args, "partial", nodes, cost=cost, expanded=self.expanded,
                                                 passages=passages))
        return result


    def adjacent_edit(self):
        """Prefer an open step, then an authorized cut, within one search."""
        graph, goal = self.graph, self.goal.goal
        rules = graph.rules
        if not (rules.prefer_adjacent_edit and self.stance is True and self.launch.entry_edge is None
                and not self.tread_start and not self.traversal_start and self.can_edit and self.dig_enabled
                and rules.max_placements == 0 and not self.prove_across_windows
                and not (self.water or graph.allow_parkour or self.can_use_passages or rules._ordinary_steps_only
                         or rules.allow_sprinting or rules.allow_open_doors or rules.open_passages or rules.pressure_passages)
                and (self.limit is None or self.limit >= 2) and not self.timed_out()):
            return
        goals = goal.goals if isinstance(goal, AnyGoal) else (goal,)
        x, y, z = self.start
        choices = {}
        for child in goals:
            if not isinstance(child, FootGoal):
                return
            a, h, b = child.position
            if abs(a - x) + abs(b - z) != 1 or abs(h - y) > 1:
                return
            if graph.in_bounds(child.position) and not (
                    h > y and (self.start, child.position) in self.launch.used_ascents):
                choices[child.position] = h - y
        if (not choices or graph.blocks.terrain.flat_stance(self.start) is not True
                or graph.blocks._dry_full_support((x, y - 1, z)) is not True):
            return

        # A blocked candidate must not conceal an open sibling. Unknown
        # terrain stays with the regular planner, never authorizes a dig.
        blocked = []
        for cell, dy in choices.items():
            if self.exhausted():
                return self.budget_result()
            self.expanded += 1
            edge = self.walk_edge(graph, self.start, cell, first=True)
            if edge is False:
                blocked.append((cell, dy))
            elif edge is True:
                plan = self.adjacent_plan(graph, cell, dy, ())
                if plan is not None:
                    return plan
            yield from self.pause()
        for cell, dy in blocked:
            if self.exhausted():
                return self.budget_result()
            self.expanded += 1
            edited = graph._edit_step(graph, self.start, cell, _NO_EDITS, self.support, self.launch.start_eye,
                                      self.resources.can_dig, self.place_count, self.launch.ascent_start,
                                      self.launch.placements, clear_runout=dy == -1 and not graph.allow_short_descent)
            yield from self.pause()
            if edited is not None and edited[2]:
                updated, actions, _ = edited
                if actions and len(updated.dug) == len(actions) and all(e.kind == "dig" for e in actions):
                    plan = self.adjacent_plan(graph._with_edits(updated, self.support), cell, dy, actions)
                    if plan is not None:
                        return plan

    def adjacent_plan(self, graph, cell, dy, actions):
        x, y, z = cell
        if (graph.blocks.terrain.flat_stance(cell) is not True
                or graph.blocks._dry_full_support((x, y - 1, z)) is not True):
            return None
        matches, faces = graph.check_goal(self.goal, cell)
        if matches is not True:
            return None
        if self.timed_out():
            return self.budget_result()
        cost = {0: self.walk, 1: self.up, -1: self.down}[dy] + len(actions) * self.edit_costs["dig"]
        return NavigationPlan(*self.args, "found", (self.start, cell), faces, cost, self.expanded, actions)


    def feasible_axial_window(self):
        # A fully observed axial approach has the farthest possible progress
        # in this window. A blocked or unknown leg stays with the normal search.
        graph, rules = self.graph, self.graph.rules
        goal = self.goal.goal
        origins = self.window.window_origins
        if (not rules.prefer_feasible_ordinary or rules._ordinary_steps_only
                or origins is None
                or not isinstance(goal, _CellGoal) or not self.goal.permits_height(self.start[1], self.start[1])
                or self.stance is not True or self.launch.entry_edge is not None
                or rules.max_digs != 0 or rules.max_placements != 0
                or self.can_edit or self.water or self.can_use_passages or graph.allow_parkour
                or self.window.handoffs is not None
                or self.window.preferred_handoffs or self.launch.defer_walk_edge is not None):
            return
        y = self.start[1]
        delta = self.goal_bounds.axial_exit(graph.origin, rules.search_radius)
        if delta is None:
            return
        metric = graph._window_metric(self.goal)
        if metric is None or not graph.blocks.terrain.cruise_stance(self.start):
            return

        nodes = [self.start]
        dx, dz = delta
        while True:
            yield from self.pause()
            if self.exhausted():
                return self.budget_result()
            source = nodes[-1]
            a, _, b = source
            destination = (a + dx, y, b + dz)
            self.expanded += 1
            in_window = graph.in_bounds(destination)
            blocks = graph.blocks
            with blocks._track_missing_sections() as missing:
                edge = self.walk_edge(graph, source, destination, first=source == self.start, bounded=in_window)
            if edge is None and self.accept_terrain is not None:
                sections = frozenset(key for key in missing if not blocks._section_observed(key)
                                     and blocks._requestable_column(tuple(axis << 4 for axis in key)) is not None)
                if sections and self.accept_terrain(_TerrainFrontier(
                    tuple(nodes), self.walk * (len(nodes) - 1), sections, destination
                )):
                    return NavigationPlan(*self.args, "unknown", expanded=self.expanded)
            if edge is not True or not blocks.terrain.cruise_stance(destination):
                return
            if not in_window:
                if (len(nodes) < 2 or source in origins or metric(source) >= min(metric(self.start), metric(graph.origin))
                        or not graph._window_handoff_open(source, destination, dx, dz)):
                    return
                if self.timed_out():
                    return self.budget_result()
                return NavigationPlan(*self.args, "partial", tuple(nodes),
                                      cost=self.walk * (len(nodes) - 1), expanded=self.expanded)
            nodes.append(destination)

    def feasible_ordinary(self):
        # Explicit feasible-first opt-in. A cheap column is only a proposal:
        # the existing complete edge and final goal checks must still accept it.
        if (not self.graph.rules._ordinary_steps_only and self.graph.rules.prefer_feasible_ordinary and self.near_bound is not None
                and self.stance is True and not (self.can_edit or self.water or self.can_use_passages
                     or self.prove_across_windows or self.preferred_exits or self.follow_point)
                and self.graph.blocks.terrain.flat_stance(self.start, allow_vegetation=True) is True):
            rejected_edges = set()
            rejected_goals = set()
            known_columns = {self.start: True}
            verified_edges = set()
            missing_columns = {}
            frontier_candidates = {}
            observe_frontier = self.accept_terrain is not None and self.window.window_origins is not None
            cheap_expanded = 0
            radius = math.floor(self.near_bound.radius)

            def cheap_distance(cell):
                gx, gz = self.near_bound.position
                return max(0, abs(cell[0]-gx)-radius) + max(0, abs(cell[2]-gz)-radius)

            def requested_sections(missing):
                bounds = self.graph.blocks._section_range(self.graph.blocks.dimension_id)
                if bounds is None:
                    return frozenset()
                return frozenset(key for key in missing
                                 if bounds[0] <= key[1] < bounds[1]
                                 and not self.graph.blocks._section_observed(key)
                                 and self.graph.blocks._requestable_column(tuple(axis << 4 for axis in key)) is not None)

            def remember_frontier(source, neighbor, previous, missing):
                # Only a goal-directed unresolved edge is worth a request;
                # this is not permission to execute its cheap prefix.
                if (not observe_frontier or cheap_distance(neighbor) >= cheap_distance(source)
                        or not requested_sections(missing)):
                    return
                path = [source]
                while previous[path[-1]] is not None:
                    path.append(previous[path[-1]])
                path.reverse()
                key = (source, neighbor)
                old = frontier_candidates.get(key)
                if old is None or len(path) < len(old):
                    frontier_candidates[key] = tuple(path)

            def verified_cost(source, destination):
                dy = destination[1]-source[1]
                edge_cost = self.up if dy > 0 else self.down if dy < 0 else self.walk
                if (self.graph.allow_parkour and dy in _PARKOUR_VERTICAL_COST
                        and not self.graph.uses_tread(source,destination)
                        and not is_stair_ascent(source,destination)
                        and not is_stair_ascent(destination,source)):
                    edge_cost *= _PARKOUR_VERTICAL_COST[dy]
                return edge_cost

            for _ in range(6):
                queue = [(cheap_distance(self.start), 0, self.start)]
                previous_cheap = {self.start: None}
                distances = {self.start: 0}
                proposed = None
                while queue and cheap_expanded < 384:
                    yield from self.pause()
                    if self.exhausted():
                        return self.budget_result()
                    _, depth, cell = heappop(queue)
                    if depth != distances[cell]:
                        continue
                    self.expanded += 1
                    cheap_expanded += 1
                    if self.near_bound._contains_column(cell[::2]) and cell not in rejected_goals:
                        proposed = cell
                        break
                    x,y,z = cell
                    for dx,dz in _HORIZONTAL_STEPS:
                        for dy in ((0,1,-1) if self.graph.allow_vertical else (0,)):
                            neighbor = (x+dx,y+dy,z+dz)
                            if ((cell,neighbor) in rejected_edges or not self.graph.in_bounds(neighbor)
                                    or depth+1 >= distances.get(neighbor, float("inf"))):
                                continue
                            if neighbor not in known_columns:
                                if observe_frontier:
                                    with self.graph.blocks._track_missing_sections() as missing:
                                        known_columns[neighbor] = self.graph.blocks.terrain.flat_stance(
                                            neighbor, allow_vegetation=True)
                                    if known_columns[neighbor] is None and missing:
                                        missing_columns[neighbor] = frozenset(missing)
                                else:
                                    known_columns[neighbor] = self.graph.blocks.terrain.flat_stance(neighbor, allow_vegetation=True)
                            if known_columns[neighbor] is not True:
                                if neighbor in missing_columns:
                                    remember_frontier(cell, neighbor, previous_cheap, missing_columns[neighbor])
                                continue
                            distances[neighbor] = depth+1
                            previous_cheap[neighbor] = cell
                            heappush(queue,(depth+1+cheap_distance(neighbor),depth+1,neighbor))
                if proposed is None:
                    break
                nodes = []
                cell = proposed
                while cell is not None:
                    nodes.append(cell)
                    cell = previous_cheap[cell]
                nodes.reverse()
                cost = Fraction(0)
                for source, destination_cell in pairwise(nodes):
                    yield from self.pause()
                    if self.exhausted():
                        return self.budget_result()
                    if (source,destination_cell) not in verified_edges:
                        self.expanded += 1
                        if observe_frontier:
                            with self.graph.blocks._track_missing_sections() as missing:
                                edge = self.walk_edge(self.graph, source, destination_cell, first=source == self.start)
                            if edge is None:
                                remember_frontier(source, destination_cell, previous_cheap, missing)
                        else:
                            edge = self.walk_edge(self.graph, source, destination_cell, first=source == self.start)
                        if edge is not True:
                            rejected_edges.add((source,destination_cell))
                            break
                        verified_edges.add((source,destination_cell))
                    cost += verified_cost(source,destination_cell)
                else:
                    matches, faces = self.graph.check_goal(self.goal, proposed, eye=self.launch.start_eye if proposed == self.start else None,
                                                    visibility_standing=self.launch.start_visibility_standing if proposed == self.start else None,
                                                    edge_pose=self.launch.entry_edge is not None and proposed == self.start)
                    if self.timed_out():
                        return self.budget_result()
                    if matches is True:
                        return NavigationPlan(*self.args, "found", tuple(nodes), faces, cost, self.expanded)
                    rejected_goals.add(proposed)
            # A complete verified route wins without speculative reads. Otherwise
            # try only a few goal-directed frontiers, proving every prefix edge
            # and observing the unresolved boundary with the ordinary checks.
            for ((_, neighbor), prefix) in sorted(
                    frontier_candidates.items(),
                    key=lambda entry: (cheap_distance(entry[0][1]), len(entry[1]), entry[0]))[:6]:
                cost = Fraction(0)
                for source, destination_cell in pairwise((*prefix, neighbor)):
                    yield from self.pause()
                    if self.exhausted():
                        return self.budget_result()
                    if (source,destination_cell) in verified_edges:
                        edge = True
                        missing = ()
                    else:
                        self.expanded += 1
                        with self.graph.blocks._track_missing_sections() as missing:
                            edge = self.walk_edge(self.graph, source, destination_cell, first=source == self.start)
                        if edge is True:
                            verified_edges.add((source,destination_cell))
                    if edge is not True:
                        sections = requested_sections(missing)
                        if (edge is None and destination_cell == neighbor and sections
                                and self.accept_terrain(_TerrainFrontier(prefix,cost,sections))):
                            return NavigationPlan(*self.args, "unknown", expanded=self.expanded)
                        break
                    cost += verified_cost(source,destination_cell)
            # Fall through unchanged to the complete search. Its own ranking
            # and higher movement families remain available in the same budget.


class _ParkourPlanningTerrain:
    """Memoized facts for a synchronous proof against one observed terrain revision."""

    def __init__(self, blocks):
        self._parkour_support = lru_cache(maxsize=4096)(blocks._parkour_support)
        self.terrain = SimpleNamespace(flight_clearance=lru_cache(maxsize=8192)(blocks.terrain.flight_clearance))

        @lru_cache(maxsize=4096)
        def floor_is_air(cell):
            return all(blocks.air(cell, layer=layer) is True for layer in (0, 1))

        @lru_cache(maxsize=4096)
        def has_gap(first, last):
            fx, y, fz = first[0] + .5, first[1], first[2] + .5
            dx, dz = last[0] - first[0], last[2] - first[2]
            samples = 4 * max(abs(dx), abs(dz))
            for index in range(1, samples):
                x, z = fx + dx * index / samples, fz + dz * index / samples
                # An overlapping edge may support the foot while its center passes over air.
                if floor_is_air((math.floor(x), y - 1, math.floor(z))):
                    return True
            return False

        self.has_gap = has_gap


def _parkour_candidate_search(blocks):
    revision = terrain = None

    def generate(view, source, in_bounds, expired, adaptive, destination):
        nonlocal revision, terrain
        if view is not blocks:
            return _parkour_chain_candidates(view, source, in_bounds, expired, adaptive, destination)
        current = blocks.dimension_id, blocks._navigation_revision
        if revision != current:
            revision, terrain = current, _ParkourPlanningTerrain(blocks)
        return _parkour_chain_candidates(terrain, source, in_bounds, expired, adaptive, destination)

    return generate


def _parkour_chain_candidates(blocks, source, in_bounds, expired=None, adaptive=True, destination=None):
    """Prove a level two-jump edge from observed supports and a stock input model."""
    if not isinstance(blocks, _ParkourPlanningTerrain):
        blocks = _ParkourPlanningTerrain(blocks)
    sx, y, sz = source
    if blocks._parkour_support((sx, y - 1, sz)) is not True:
        return {}

    def center(cell):
        return cell[0] + .5, float(y), cell[2] + .5

    def clear_pad(cell):
        x, _, z = cell
        return (in_bounds(cell) and blocks._parkour_support((x, y - 1, z)) is True
                and blocks.terrain.flight_clearance(center(cell), center(cell)) is True)

    if destination is not None and (destination[1] != y or not clear_pad(destination)):
        return {}

    # The maximum sprint stride bounds both runway and launch carry. The air
    # acceleration and drag bound the subsequent stride regardless of heading.
    ground_stride = _manual_acceleration(.13, True, True) / (1 - _GROUND_FRICTION)
    runway_length = _PARKOUR_RUNUP_LIMIT * ground_stride
    air_stride = max(ground_stride + .2, _manual_acceleration(.13, False, True) / (1 - _AIR_FRICTION))
    first_reach = runway_length + _PARKOUR_FLIGHT_LIMIT * air_stride + 1.15
    second_reach = _PARKOUR_FLIGHT_LIMIT * (air_stride + .2) + 1.15
    radius = math.ceil(first_reach if destination is not None else first_reach + second_reach)
    pads = tuple((x, y, z) for x in range(sx - radius, sx + radius + 1)
                 for z in range(sz - radius, sz + radius + 1) if clear_pad((x, y, z)))
    runway = tuple(cell for cell in pads if math.hypot(cell[0] - sx, cell[2] - sz) <= runway_length + 1.15)
    landings = pads if destination is None else (destination,)

    def launch_profiles(middle, yaw):
        # Sprint speed observations can arrive after either of the first two inputs.
        profiles = []
        for walk_frames in (1, 2):
            pose = _ParkourChainPose(center(source), (0., 0., 0.))
            launches = []
            for tick in range(_PARKOUR_RUNUP_LIMIT):
                outside_source = _block_column(pose.feet[0], pose.feet[2]) != (sx, sz)
                if (tick >= walk_frames and (adaptive or outside_source)
                        and (contacts := _parkour_first_contacts(blocks, pose, yaw, middle))):
                    launches.append((outside_source, contacts))
                speed = .10 if tick < walk_frames else .13
                pose = _ParkourChainInput(yaw, 1., speed).advance(blocks, runway, y, tick, pose)
                if pose is None or not _parkour_runway_coast(blocks, runway, pose):
                    break
            profiles.append(launches)
        return profiles

    found = {}
    for middle in pads:
        if expired is not None and expired():
            return {}
        mx, _, mz = middle
        if not 1 < math.hypot(mx - sx, mz - sz) <= first_reach or not blocks.has_gap(source, middle):
            continue
        destinations = tuple(
            landing for landing in landings if abs(landing[0] - sx) + abs(landing[2] - sz) > 1
            and 1 < math.hypot(landing[0] - mx, landing[2] - mz) <= second_reach and blocks.has_gap(middle, landing)
        )
        for heading, yaw in enumerate(_parkour_launch_yaws(center(source), middle)):
            if heading and not adaptive:
                break
            possible = [landing for landing in destinations if landing not in found
                        or (heading == 0 and found[landing].second_drive_limit > 1)]
            if not possible:
                break
            profiles = launch_profiles(middle, yaw)
            if not all(profiles):
                continue
            for landing in possible:
                if expired is not None and expired():
                    return {}
                limits = [] if heading else [1]
                if adaptive and landing not in found:
                    limits.append(_PARKOUR_FLIGHT_LIMIT)
                for limit in limits:
                    if all(any((outside_source or limit > 1)
                               and all(_parkour_second_launch(blocks, middle, landing, *contact, limit,
                                                              full_support=limit > 1) is not None for contact in contacts)
                               for outside_source, contacts in launches) for launches in profiles):
                        found[landing] = _ParkourChain(runway, middle, landing, limit, yaw if heading else None)
                        break
    return found
