"""One resumable plan across verified, edited and optimistic search passes."""

from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from fractions import Fraction
from ._route_contracts import _NavigationEditResources
from heapq import heappop, heappush
from itertools import pairwise
import math

from .stair_motion import Surface
from ._navigation_moves import MoveSet
from .blocks import Blocks

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ._navigation_graph import _StandingGraph
from .navigation import (
    AnyGoal, BlockFaceGoal, BoxGoal, Cell, EntityNearGoal, FootGoal, NavigationEdit,
    NavigationPassage, NavigationPlan, NearXZGoal, Point, XZGoal, _HORIZONTAL_STEPS, _matches_by_cell, _singleton_goal,
)
from ._navigation_expansion import SearchPass
from ._navigation_turn import advance_side_exit, clipped_goal_turn
from ._navigation_edits import (
    _NO_EDITS, _TerrainFrontier, _WindowHandoff,
)
from ._navigation_goals import (
    PlacementProbe, _GoalBounds, _block_face_cells, _water_crossing_span,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchLaunch:
    placements: PlacementProbe
    used_ascents: set[tuple[Cell, Cell]] | frozenset[tuple[Cell, Cell]] = frozenset()
    start_eye: Point | None = None
    entry_edge: Callable[[Cell], bool | None] | None = None
    offset_tread: bool = False
    ordinary_start: Callable | None = None
    supported_step_start: Callable | None = None
    ascent_start: tuple[Point, tuple[float, float]] | None = None
    start_visibility_standing: Callable[[], bool] | None = None
    defer_walk_edge: Callable[['_StandingGraph', Cell, Cell], bool] | None = None


@dataclass(slots=True)
class DetourProgress:
    """A live walk-only proof can change priority without losing its open set."""
    active: bool = False
    favor_unseen: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchWindow:
    window_origins: set[Cell] | frozenset[Cell] | None = None
    handoffs: list[_WindowHandoff] | None = None
    preferred_handoffs: tuple[Cell, ...] = ()
    detour: bool = False
    skip_jump_chains: bool = False
    detour_progress: DetourProgress | None = None
    require_edit: bool = True
    accept_terrain: Callable[[_TerrainFrontier], bool] | None = None
    section_coverage: Callable[[Cell, set[Cell]], tuple[bool, bool]] | None = None
    follow_partial: list[NavigationPlan] | None = None
    clipped_unknown: list[tuple[NavigationPlan, NavigationPlan | None]] | None = None


class _OrdinaryPlanEdgeMemo:
    """Definite non-entry geometry within one read-only plan and terrain collector."""

    def __init__(self, graph, *, level_only=False):
        self.graph = graph
        self.level_only = level_only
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
        # With compound movement enabled, share only successful adjacent
        # level edges on this exact graph. Do not add terrain reads to classify them.
        if self.level_only and (source[1] != destination[1]
                or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1):
            return self.graph.edge(source, destination)
        result = self.graph.edge(source, destination)
        if (result is True or result is False and not self.level_only) and len(self._edges) < 32768:
            self._edges[key] = result
        return result


class StandingSearch:
    """One budget and observation history across all passes of a search."""

    def __init__(self, graph, start, goal, launch: SearchLaunch, resources: _NavigationEditResources,
                 window: SearchWindow, limit, expired, should_pause):
        self.graph, self.start, self.goal = graph, start, goal
        self.launch, self.resources, self.window = launch, resources, window
        self.limit, self.expired, self.should_pause = limit, expired, should_pause
        self.accept_terrain = window.accept_terrain
        self.exit_axes = ()

    def pause(self):
        if self.should_pause is not None and self.should_pause():
            yield self.expanded

    def timed_out(self):
        return self.expired is not None and self.expired()

    def exhausted(self):
        return (self.limit is not None and self.expanded >= self.limit) or self.timed_out()

    def budget_result(self):
        return NavigationPlan(*self.args, "budget", expanded=self.expanded)

    def tower_step(self, window, graph, source, edits, *, first):
        """Use the same placement and launch constraints for expansion and replay."""
        if not self.can_edit or not graph.rules.allow_tower:
            return None
        return window._tower_step(graph, source, edits, self.support, self.place_count,
                                  self.launch.placements, self.launch.start_eye if first else None,
                                  self.resources.can_dig if self.dig_enabled else None)

    @staticmethod
    def replay_stance(graph, nodes, index):
        terrain = graph.blocks.terrain
        cell = nodes[index]
        if terrain.cruise_stance(cell):
            return True
        # Only reuse ice at a bank of a supported axial drop. A jump,
        # tower or climb cannot borrow the descent's friction model.
        if not terrain.ice_stance(cell):
            return False
        for a, b in pairwise(nodes[max(0, index - 1):index + 2]):
            if (a[1] - b[1] != 1 or abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1
                    or not terrain.ice_descent(a, b)):
                return False
        return len(nodes) > 1

    def recheck_route(self, nodes, expected):
        """Reprice a fixed sequence without expanding alternatives or trusting old edits."""
        if (self.admit() is not None or self.stance is not True or self.tread_start
                or self.traversal_start or not self.replay_stance(self.graph, nodes, 0)):
            return None
        if self.select_passes() is not None:
            return None
        towers = self.moves.tower_edges(expected)
        graph, edits = self.graph, _NO_EDITS
        edited_graph = graph._for_edit_pass()
        offset, cost = 0, Fraction()
        for index, (a, b) in enumerate(pairwise(nodes)):
            if self.timed_out() or graph.check_goal(self.goal, a)[0] is not False:
                return None
            first = index == 0
            if (a, b) in towers:
                tower = self.tower_step(edited_graph, graph, a, edits, first=first)
                if tower is None:
                    return None
                edits, actions, confirmed = tower
                if not confirmed or actions != expected[offset:offset + len(actions)]:
                    return None
                graph = edited_graph._with_edits(edits, self.support)
                offset += len(actions)
                cost += self.moves.tower_price(actions)
                continue
            dy = b[1] - a[1]
            price = self.moves.dry_price(graph, a, b)
            if price is None or dy and (a, b) in self.launch.used_ascents:
                return None
            edge = self.walk_edge(graph, a, b, first=first)
            if offset < len(expected) and expected[offset].stance == a:
                if (edge is not False or not self.can_edit or dy == -1 and not self.dig_enabled
                        or abs(dy) > 1 or abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1):
                    return None
                result = edited_graph._edit_step(
                    graph, a, b, edits, self.support, self.launch.start_eye if first else None,
                    self.resources.can_dig, self.place_count, self.launch.ascent_start if first else None,
                    self.launch.placements, expected=expected[offset:],
                    clear_runout=dy == -1 and not graph.allow_short_descent)
                if result is None:
                    return None
                edits, actions, confirmed = result
                if not confirmed or not actions or tuple(actions) != expected[offset:offset + len(actions)]:
                    return None
                offset += len(actions)
                cost += sum(self.moves.edit_price(action) for action in actions)
                graph = edited_graph._with_edits(edits, self.support)
                edge = self.walk_edge(graph, a, b, first=first)
            if edge is not True or not self.replay_stance(graph, nodes, index + 1):
                return None
            cost += price
        if offset != len(expected) or not self.goal.replay_endpoint(graph, nodes[-1]):
            return None
        return cost

    def plans(self) -> Generator[int, None, NavigationPlan]:
        rejected = self.admit()
        if rejected is not None:
            return rejected
        rejected = self.select_passes()
        if rejected is not None:
            return rejected
        for attempt in (self.adjacent_edit, self.feasible_axial_window, self.feasible_crossing, self.feasible_ordinary):
            result = yield from attempt()
            if result is not None:
                return result
        # Search verified movement before routes requiring more observations.
        for optimistic, allow_edits in self.searches:
            if not optimistic and self.stance is None:
                continue
            if optimistic:
                if not self.uncertain:
                    break
                # A region outside this window cannot replace a verified
                # exit with a final match, even on fully observed terrain.
                if self.partial is not None and self.outside_window:
                    break
                # An unresolved exit already keeps this result unknown. Without
                # terrain requests a speculative walk cannot improve it.
                # An exact required stand can still disprove a conjunction.
                if (self.water and self.unresolved_exit and self.accept_terrain is None
                        and self.required_foot is None and self.partial is None
                        and not (self.can_edit or self.can_use_passages)):
                    break

            if (progress := self.window.detour_progress) is not None:
                progress.active = self.window.detour and not self.can_edit
            try:
                result = yield from SearchPass(self, optimistic, allow_edits).run()
            finally:
                if progress is not None:
                    progress.active = False
            if result is not None:
                return result
        if self.partial is not None:
            nodes, cost, passages, turns = self.partial
            return NavigationPlan(*self.args, "partial", nodes, cost=cost, expanded=self.expanded, passages=passages, water_turns=turns)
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
        self.wading_start = self.graph.wading_start(self.start)
        self.traversal_start = (not self.wading_start and self.actual_feet is not None
                                and self.graph.traversal_pose(self.start, self.actual_feet))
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

        self.uncertain = self.stance is None
        self.moves = MoveSet(self.graph, offset_tread=self.launch.offset_tread, dig_ticks=self.resources.dig_ticks)

        # The no-edit pass and the empty overlay share the exact same
        # graph. Projected edits and recentered windows have their own
        # graphs and bypass the memo in walk_edge.
        rules = self.graph.rules
        repeated_edges = self.resources.editable or isinstance(self.goal.goal, (FootGoal, NearXZGoal))
        self.ordinary_memo = None
        if (repeated_edges and type(self.graph.blocks) is Blocks
                and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages)
                and self.window.handoffs is None and not self.window.preferred_handoffs
                and self.window.follow_partial is None):
            level_only = (rules.allow_swimming or rules.allow_parkour
                          or self.graph.allow_water or self.graph.allow_parkour)
            self.ordinary_memo = _OrdinaryPlanEdgeMemo(self.graph, level_only=level_only)

    def start_stance(self):
        if self.wading_start:
            return True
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

    def select_passes(self):
        self.destination = _singleton_goal(self.goal.goal)
        self.goal_bounds = _GoalBounds.resolve(self.graph, self.goal)
        goal_xz, face_cells = self.goal_bounds.goal_xz, self.goal_bounds.face_cells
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
            self.goal_in_window = self.graph._sphere_intersects_window(self.follow_point, self.goal.goal.radius)
        # Edit admission may use looser bounds. For choosing a verified
        # approach, every matching column must be beyond a window edge.
        self.outside_window = not self.goal_in_window or (
            not self.prove_across_windows and _matches_by_cell(self.goal.goal)
            and bool(self.goal_bounds.axial_exits(self.graph.origin, self.graph.rules.search_radius)))
        self.support = self.graph._supports_to_place(self.resources.placement_materials) if self.goal_in_window else ()
        self.place_count = sum(count for _, count in self.support)
        if self.graph.rules.max_placements is not None:
            self.place_count = min(self.place_count, self.graph.rules.max_placements)
        self.dig_enabled = self.resources.can_dig is not None and self.graph.rules.max_digs != 0 and self.graph.rules.dig_blocks != ()
        self.can_edit = self.goal_in_window and (self.place_count > 0 or self.dig_enabled)
        self.pressure_doors = ({door for _, door in self.graph.rules.pressure_passages if door not in self.graph.rules.excluded_passages}
                          if self.graph.allow_door else set())
        self.can_use_passages = self.graph.allow_door and bool(self.graph.rules.allow_open_doors or self.graph.rules.open_passages or self.pressure_doors)
        self.water = self.graph.allow_water
        unedited = self.goal
        self.blocked_goals = frozenset()
        if self.goal_in_window and (self.dig_enabled or self.goal.children):
            unedited, self.blocked_goals = self.goal.unedited_goal(self.graph, self.start)
        self.unedited_bounds = (self.goal_bounds if unedited is None or unedited is self.goal
                                else _GoalBounds.resolve(self.graph, unedited))
        self.searches = [(False, False)]
        if self.can_edit:
            if self.graph.rules.edit_policy == "cost":
                # Empty and edited terrain states compete in one frontier.
                self.searches = [(False, True)]
            elif self.blocked_goals and self.dig_enabled:
                # A solid destination needs a dig. Keep the ordinary pass
                # for partial progress when editing fails.
                self.searches.insert(0, (False, True))
            else:
                self.searches.append((False, True))
        self.searches.append((True, self.can_edit))
        self.proof_metric = self.proof_start_distance = None
        self.preferred_exits = None
        if self.prove_across_windows:
            assert self.window.window_origins is not None
            # A detour can include priced edits, but its window crossings
            # must still be confirmed walking edges, never speculative terrain.
            if self.window.detour and (self.can_use_passages or self.water or self.window.require_edit):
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
        if result is None and first and self.launch.supported_step_start is not None:
            # Use the same dry stance as execution on the first gap or drop.
            start = self.launch.supported_step_start(source, destination)
            if graph.supported_step_candidate(source, destination, start, bounded=bounded):
                result = True
        if result is True and self.launch.defer_walk_edge is not None and self.launch.defer_walk_edge(graph, source, destination):
            return None
        return result

    def route_to(self, state, previous, *, using_states=False, edits_by_arrival=None, ranks=None):
        path = []
        actions = []
        turns = []
        while state is not None:
            yield from self.pause()
            path.append(state[0] if using_states else state)
            if edits_by_arrival and state in edits_by_arrival:
                actions.extend(reversed(edits_by_arrival[state]))
            predecessor = previous[state]
            if self.water and predecessor is not None:
                a, b = (predecessor[0] if using_states else predecessor), path[-1]
                shallow = len(path) == 1 and a[1] == b[1] + 1
                if a[0] != b[0] and a[2] != b[2] and (shallow or _water_crossing_span(a, b) is not None):
                    graph = self.graph._with_edits(predecessor[1], self.support) if using_states else self.graph
                    if using_states and state[2] != graph.origin:
                        graph = graph._with_origin(state[2])
                    check = graph.blocks.terrain.shallow_arrival if shallow else graph.blocks.terrain.bent_water_crossing
                    shore = check(a, b, in_bounds=graph.in_bounds)
                    if shore and shore.bend is not None:
                        turns.append((a, shore.bend.corner, b))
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
                tuple(action for action in ordered if isinstance(action, NavigationPassage)), tuple(reversed(turns)))


    def read_face_targets(self, state, cell):
        if (isinstance(state.goal, BlockFaceGoal) and state.block_exists is None
                and cell in _block_face_cells(state.goal.position)):
            self.graph.blocks.observed_block(state.goal.position)
        for child in state.children:
            self.read_face_targets(child, cell)


    def finish_without_route(self, status, *, approach=None):
        result = NavigationPlan(*self.args, status, expanded=self.expanded)
        # A complete detour or a pending terrain request takes priority
        # over a shorter approach to a known side exit.
        if status == "unknown" and self.clipped and self.window.clipped_unknown is not None:
            self.window.clipped_unknown.append((result, approach))
        elif approach is not None:
            return approach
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
            if cell == self.start or edits.dug or edits.placed:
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
            nodes, _, passages, turns = yield from self.route_to(best_state, previous, using_states=using_states,
                                                     edits_by_arrival=edits_by_arrival)
            if self.timed_out():
                return self.budget_result()
            _, cost = best
            self.window.follow_partial.append(NavigationPlan(*self.args, "partial", nodes, cost=cost, expanded=self.expanded,
                                                 passages=passages, water_turns=turns))
        return result


    def adjacent_edit(self):
        """Prefer an open step, then an authorized cut, within one search."""
        graph, goal = self.graph, self.goal.goal
        rules = graph.rules
        if not (rules.edit_policy == "adjacent" and self.stance is True and self.launch.entry_edge is None
                and not self.tread_start and not self.traversal_start and self.can_edit and self.dig_enabled
                and not self.prove_across_windows and not self.can_use_passages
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

        # Only the local probe uses the edit graph. Sprinting, swimming
        # and placement remain available on a subsequent general search.
        graph = graph._for_edit_pass()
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
                                      self.resources.can_dig, 0, self.launch.ascent_start,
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
        cost = self.moves.price_landing(self.graph, self.start, cell, self.moves.adjacent[dy])
        cost += sum(self.moves.edit_price(action) for action in actions)
        return NavigationPlan(*self.args, "found", (self.start, cell), faces, cost, self.expanded, actions)


    def feasible_axial_window(self):
        # Try straight dry prefixes before exploring the entire area.
        # A goal beyond a corner offers two separate cardinal exits.
        graph, rules = self.graph, self.graph.rules
        origins = self.window.window_origins
        # A fixed sphere can guide a partial exit only when its conservative
        # column bounds put every possible match beyond this window. The
        # eventual arrival still uses the actual three-dimensional feet.
        # The probe checks every adjacent edge, including hard exclusions.
        # Priced regions need the full cost comparison in the ordinary pass.
        if (not rules.prefer_feasible_ordinary or any(region.extra_cost for region in rules.step_regions)
                or origins is None
                or not (self.goal.fixed_walk_goal() or self.goal.fixed_click_goal())
                or self.stance is not True
                or rules.max_digs != 0 or rules.max_placements != 0
                or self.can_edit or self.can_use_passages
                or self.window.handoffs is not None
                or self.window.preferred_handoffs or self.launch.defer_walk_edge is not None):
            return
        exits = self.goal_bounds.axial_exits(graph.origin, rules.search_radius)
        if not exits:
            return
        metric = graph._window_metric(self.goal)
        if metric is None or not graph.blocks.terrain.cruise_stance(self.start):
            return

        # Keep the same eligibility for a bent approach in the confirmed
        # search if neither straight line works.
        self.exit_axes = exits
        self.exit_metric = metric
        self.exit_limit = min(metric(self.start), metric(graph.origin))

        # Contact starts need the first-edge callback in the normal pass.
        # The straight probe also cannot climb or descend to another level.
        if self.launch.entry_edge is not None or not self.goal.permits_height(self.start[1], self.start[1]):
            return

        # A missing column on one axis must not force an observation when
        # another verified exit can already advance the same goal.
        pending = []
        for dx, dz in exits:
            result = yield from self.probe_axial_exit(dx, dz)
            if isinstance(result, _TerrainFrontier):
                pending.append(result)
            elif result is not None:
                return result
        # A missing dry exit must not preempt a usable swimming route.
        if self.water:
            return
        for frontier in pending:
            if self.accept_terrain(frontier):
                return NavigationPlan(*self.args, "unknown", expanded=self.expanded)

    def probe_axial_exit(self, dx, dz):
        graph = self.graph
        y = self.start[1]
        nodes = [self.start]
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
                if sections:
                    return _TerrainFrontier(tuple(nodes), self.moves.walk * (len(nodes) - 1), sections, destination)
            if edge is not True or not blocks.terrain.cruise_stance(destination):
                return
            if not in_window:
                if not self.advancing_cell(source) or not graph._window_handoff_open(source, destination, dx, dz):
                    return
                if self.timed_out():
                    return self.budget_result()
                return NavigationPlan(*self.args, "partial", tuple(nodes),
                                      cost=self.moves.walk * (len(nodes) - 1), expanded=self.expanded)
            nodes.append(destination)

    def advancing_cell(self, cell):
        return cell not in self.window.window_origins and self.exit_metric(cell) < self.exit_limit

    def ordinary_cost(self, source, destination):
        dy = destination[1] - source[1]
        cost = self.moves.up if dy > 0 else self.moves.down if dy < 0 else self.moves.walk
        return self.moves.price_landing(self.graph, source, destination, cost)

    def opens_window(self, prefix, *, limit=None, avoid=()):
        """Prove a reversible approach and an advancing exit beyond this window."""
        turn = prefix[-1]
        shifted = self.graph._with_origin(turn)
        for a, b in pairwise(reversed(prefix)):
            yield from self.pause()
            if self.timed_out() or (a, b) in self.launch.used_ascents or shifted.edge(a, b) is not True:
                return False
        # Use the ordinary dry proposal only. No speculative search or
        # nested lookahead. Charge even a discarded proposal to this pass.
        if limit is None:
            limit = self.expanded + self.exit_credit(self.expanded)
        future = StandingSearch(
            shifted, turn, self.goal,
            SearchLaunch(placements=self.launch.placements, used_ascents=self.launch.used_ascents),
            self.resources, SearchWindow(window_origins=self.window.window_origins | {turn}),
            limit, self.expired, self.should_pause)
        if future.admit() is not None or future.select_passes() is not None:
            return False
        future.expanded = self.expanded
        plan = yield from future.feasible_axial_window()
        if plan is None:
            plan = yield from future.feasible_ordinary(allow_turn=False)
        self.expanded = future.expanded
        return (plan is not None and plan.status in ("found", "partial")
                and not self.graph._in_horizontal_bounds(plan.endpoint)
                and not any(cell in avoid for cell in plan.nodes)
                and set(prefix).isdisjoint(plan.nodes[1:]))

    def settled_exit(self, cell):
        """Verify an outward step after advancing on a target axis."""
        x, y, z = cell
        graph = self.graph
        ox, _, oz = graph.origin
        # Moving back toward the centerline can shorten the distance
        # while undoing a detour. Keep those exits for exhaustive search.
        boundary = max(abs(x - ox), abs(z - oz)) == graph.rules.search_radius
        if (not (boundary or self.water) or not self.advancing_cell(cell)
                or not any((x - ox) * dx + (z - oz) * dz > 0 for dx, dz in self.exit_axes)
                or not graph.blocks.terrain.cruise_stance(cell)):
            return False
        if boundary and graph.dry_window_exit(cell, self.launch.used_ascents):
            return True
        # A swim can cross the boundary in one movement. Recenter on
        # dry ground only if the far bank fits the window from here.
        if self.water:
            for dx, dz in self.exit_axes:
                span = graph.blocks.terrain.water_surface_extent(cell, dx, dz, graph.rules.search_radius)
                if span is None or span < 4:
                    continue
                bank = x + dx * span, y, z + dz * span
                if graph._window_handoff_open(cell, bank, dx, dz):
                    return True
        return False

    def feasible_crossing(self):
        """Probe an observed straight crossing that ends at the requested goal."""
        graph, rules = self.graph, self.graph.rules
        if (not self.water or not rules.prefer_feasible_ordinary or self.moves.water_penalty
                or rules.max_digs != 0 or rules.max_placements != 0 or self.can_use_passages
                or self.prove_across_windows or self.exit_axes or not self.goal_in_window
                or self.stance is not True or self.wading_start or self.launch.entry_edge is not None
                or not isinstance(self.destination, (FootGoal, XZGoal, NearXZGoal, BoxGoal))):
            return
        # Leave the start and any dry step before the water to the regular
        # search. The enclosing columns can suggest a direction, never arrival.
        axes = self.goal_bounds.axial_exits(self.start, 1)
        if len(axes) != 1:
            return
        yield from self.pause()
        if self.exhausted():
            return self.budget_result()
        dx, dz = axes[0]
        x, y, z = self.start
        limit = rules.search_radius + dx * (graph.origin[0] - x) + dz * (graph.origin[2] - z)
        span = graph.blocks.terrain.water_surface_extent(self.start, dx, dz, limit)
        if span is None or span < 4:
            return
        bank = x + dx * span, y, z + dz * span
        matches, faces = graph.check_goal(self.goal, bank)
        if matches is not True:
            return
        # This is one normal graph edge. Air, geometry, braking space,
        # entry deferrals and the live time reserve all apply.
        self.expanded += 1
        edge = self.walk_edge(graph, self.start, bank, first=True)
        if self.timed_out():
            return self.budget_result()
        if edge is True:
            return NavigationPlan(*self.args, "found", (self.start, bank), faces,
                                  span * self.moves.walk, self.expanded)

    def exit_credit(self, expanded):
        # Reserve most of the remaining expansions for the next windows.
        return 384 if self.limit is None else min(384, (self.limit - expanded) // 8)

    def exit_probe_done(self, fallback):
        return fallback is not None and self.expanded - fallback.expanded >= self.exit_credit(fallback.expanded)

    def exit_result(self, fallback):
        """Keep a proved exit when only expansion credit has run out."""
        if fallback is None or self.timed_out():
            return self.budget_result()
        return replace(fallback, expanded=self.expanded)

    def confined_drop(self, nodes):
        """Prefer another exit over a one-way ledge or a low tunnel."""
        # A diversion on the last approach can take us past the entrance
        # of a short tunnel whose far end already contains the target.
        if not self.goal_bounds.axial_exits(nodes[-1], self.graph.rules.search_radius):
            return None
        for source, landing in pairwise(nodes):
            x, y, z = landing
            if (source[1] > y and (source[1] - y > 1
                                  or self.graph.blocks.terrain.stance_clearance((x, y + 3, z)) is False)
                    and self.graph.edge(landing, source) is False):
                return source, landing
        return None

    def feasible_ordinary(self, *, allow_turn=True):
        # Explicit feasible-first opt-in. A cheap column is only a proposal:
        # the existing complete edge and final goal checks must still accept it.
        rules = self.graph.rules
        goals = self.destination.goals if isinstance(self.destination, AnyGoal) else (self.destination,)
        # Retain the original local solver for short wet searches. After a
        # window crossing the last approach may still be dry.
        crossed = self.window.window_origins and len(self.window.window_origins) > 1
        local = (not self.water or crossed) and all(isinstance(goal, NearXZGoal) for goal in goals)
        distant = self.exit_axes and isinstance(self.destination, (BoxGoal, NearXZGoal, XZGoal))
        if (not rules._ordinary_steps_only and rules.prefer_feasible_ordinary
                and rules.max_digs == rules.max_placements == 0
                and (local or distant)
                and self.stance is True and not (self.can_edit or self.can_use_passages
                     or self.prove_across_windows or self.preferred_exits or self.follow_point)
                and self.graph.blocks.terrain.flat_stance(self.start, allow_vegetation=True) is True):
            low = None
            rejected_edges = set()
            rejected_goals = set()
            known_columns = {self.start: True}
            verified_edges = set()
            missing_columns = {}
            frontier_candidates = {}
            # A dry proposal can compete with a swim. A missing dry column
            # must not request terrain ahead of a verified crossing.
            observe_frontier = (not self.water and not self.exit_axes
                                and self.accept_terrain is not None and self.window.window_origins is not None)
            cheap_expanded = 0
            # One frontier and allowance for the whole disjunction. The
            # bounding squares guide search but cannot establish arrival.
            columns = ((self.goal_bounds._horizontal_extent(),) if distant else
                       tuple(_GoalBounds._radius_columns(*goal.position, math.floor(goal.radius)) for goal in goals))

            def cheap_distance(cell):
                x, _, z = cell
                return min(max(0, left-x, x-right) + max(0, near-z, z-far)
                           for left, right, near, far in columns)

            def proposed_endpoint(cell):
                if self.exit_axes:
                    return self.settled_exit(cell)
                return any(goal._contains_column(cell[::2]) for goal in goals)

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

            for _ in range(6):
                queue = [(cheap_distance(self.start), 0, self.start)]
                previous_cheap = {self.start: None}
                distances = {self.start: 0}
                proposed = None
                while queue and cheap_expanded < 384:
                    yield from self.pause()
                    if self.exit_probe_done(low) or self.exhausted():
                        return self.exit_result(low)
                    _, depth, cell = heappop(queue)
                    if depth != distances[cell]:
                        continue
                    self.expanded += 1
                    cheap_expanded += 1
                    # A distant goal cannot match locally. Stop at a usable
                    # boundary, then validate its whole approach just as we
                    # would a terminal column. Keep the original goal.
                    if cell not in rejected_goals and proposed_endpoint(cell):
                        proposed = cell
                        break
                    x,y,z = cell
                    for dx,dz in _HORIZONTAL_STEPS:
                        for dy in ((0,1,-1) if self.graph.allow_vertical else (0,)):
                            neighbor = (x+dx,y+dy,z+dz)
                            if ((cell,neighbor) in rejected_edges or not self.graph.in_bounds(neighbor)
                                    or dy == 1 and (cell, neighbor) in self.launch.used_ascents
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
                    if self.exit_probe_done(low) or self.exhausted():
                        return self.exit_result(low)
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
                    cost += self.ordinary_cost(source, destination_cell)
                else:
                    if self.exit_axes:
                        if self.timed_out():
                            return self.budget_result()
                        candidate = NavigationPlan(*self.args, "partial", tuple(nodes), cost=cost, expanded=self.expanded)
                        drop = self.confined_drop(nodes)
                        if drop is None:
                            if allow_turn and low is None:
                                return (yield from advance_side_exit(self, candidate))
                            return candidate
                        if low is None:
                            low = candidate
                        rejected_edges.add(drop)
                        continue
                    matches, faces = self.graph.check_goal(self.goal, proposed, eye=self.launch.start_eye if proposed == self.start else None,
                                                    visibility_standing=self.launch.start_visibility_standing if proposed == self.start else None,
                                                    edge_pose=self.launch.entry_edge is not None and proposed == self.start)
                    if self.timed_out():
                        return self.budget_result()
                    if matches is True:
                        return NavigationPlan(*self.args, "found", tuple(nodes), faces, cost, self.expanded)
                    rejected_goals.add(proposed)
            if low is not None:
                return self.exit_result(low)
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
                    cost += self.ordinary_cost(source, destination_cell)
            if allow_turn and not self.exit_axes and self.goal_in_window and not frontier_candidates:
                return (yield from clipped_goal_turn(self, previous_cheap, distances))
