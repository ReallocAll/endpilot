"""Rank and expand standing states, retaining evidence for window exits and missing terrain."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import cache
from heapq import heappop, heappush
from itertools import count, pairwise

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ._navigation_graph import _StandingGraph
from ._water_terrain import BendBanks
from ._navigation_shelf import shelf_exit
from ._navigation_turn import DetourTurn
from .navigation_terrain_facts import is_dry_air
from .navigation import (
    Cell, FootGoal, NavigationPlan, NearXZGoal, XZGoal, _ENTRY_STEPS, _HORIZONTAL_STEPS, _PARKOUR_STRIDE,
)
from ._navigation_edits import (
    _EditProposal, _EditState, _NO_EDITS, _RouteRank, _TerrainFrontier,
)
from ._navigation_goals import (
    _VisibilityBudgetExhausted,
)


@dataclass(frozen=True, slots=True)
class Expansion:
    state: object
    rank: _RouteRank
    cell: Cell
    edits: _EditState
    origin: Cell
    window: _StandingGraph
    graph: _StandingGraph
    is_start: bool
    entering: bool


@dataclass(frozen=True, slots=True)
class PendingParkour:
    node: Expansion
    landing: Cell | None = None
    adaptive: bool = False


@dataclass(frozen=True, slots=True)
class PendingEdit:
    parent: object
    proposal: _EditProposal


class SearchPass:
    """Own the open set and predecessor evidence for one capability set."""

    def __init__(self, search, optimistic: bool, allow_edits: bool):
        self.search = search
        self.optimistic = optimistic
        self.allow_edits = allow_edits
        self.mixed = (allow_edits and not optimistic and not search.prove_across_windows
                      and search.graph.rules.edit_policy == "cost")
        self.collect_unedited = not allow_edits or self.mixed
        self.blocked_goals = search.blocked_goals if allow_edits and search.dig_enabled else frozenset()
        self.using_states = self.allow_edits or self.search.can_use_passages
        self.search_graph = search.graph._for_edit_pass() if allow_edits else search.graph
        # A flight can lead to the first edit on observed terrain. Keep
        # momentum chains off speculative overlays and cross-window edit proofs.
        self.prefix_graph = (search.graph if allow_edits and search.graph.allow_parkour
                             and not optimistic and not search.prove_across_windows else self.search_graph)
        self.strides = search.moves.for_pass(self.prefix_graph)
        self.plain_strides = tuple(step for step in self.strides
                                   if (step[1] == 1 and abs(step[0]) <= 1
                                       or self.prefix_graph.allow_parkour and step[:2] == (0, _PARKOUR_STRIDE)))
        self.banks = BendBanks(search.graph.blocks) if search.water else None
        self.search_goal = self.search.terrain_goal if self.optimistic and self.search.terrain_goal is not None else self.search.goal
        bounds = search.goal_bounds if allow_edits else search.unedited_bounds
        self.shallow_bounds = None
        self.missing_arrivals = []
        if (not (optimistic or self.using_states or search.outside_window)
                and isinstance(self.search_goal.goal, (NearXZGoal, FootGoal))
                and search.graph.permits_shallow_arrival()):
            self.shallow_bounds = bounds._horizontal_extent()
        # Price the longest stride, but use the cheaper post-edit ladder
        # floor as well. The bound must apply to both halves of the route.
        self.lower_bound = bounds.estimate_for(
            search.graph, self.search_graph, self.strides, search.moves, has_entry=search.launch.entry_edge is not None,
        )
        if self.using_states and bounds.children:
            # Edits and passage histories share one distance per cell in this pass.
            self.lower_bound = cache(self.lower_bound)
        # Weight only the queue priority. Receipts keep the original prices.
        weight = Fraction(self.search_graph.rules.edit_heuristic_weight) if allow_edits else 1
        if self.search.window.detour:
            weight = Fraction(self.search_graph.rules.detour_heuristic_weight)
        bound = self.lower_bound
        self.estimate = bound if weight == 1 else lambda cell: weight * bound(cell)
        # A weighted estimate can settle an expensive predecessor first.
        # Freeze its full edit state so later paths cannot rewrite the cost
        # or actions of its already expanded descendants.
        self.closed = set() if weight != 1 else None
        self.detour_costs = None
        self.turn = None
        progress = self.search.window.detour_progress
        self.seen_cells = set() if progress is not None and not search.can_edit and weight == 1 else None
        if self.search.window.detour and not search.can_edit and weight > 1:
            self.detour_costs = {}
            self.extra_weight = weight - 1
            self.window_diameter_cost = 4 * search.graph.rules.search_radius * search.moves.walk
            if progress is not None:
                self.turn = DetourTurn.for_search(search)
        self.sequence = count()
        start_rank = _RouteRank(Fraction(0))
        self.initial = (self.search.start, _NO_EDITS, self.search.graph.origin) if self.using_states else self.search.start
        self.queue = [self.queue_entry(self.search.start, start_rank, self.initial)]
        self.previous = {self.initial: None}
        self.ranks = {self.initial: start_rank}
        self.edits_by_arrival = {}
        self.unknown_steps = {}

    def queue_entry(self, cell, rank, state):
        # Equal f scores span whole rectangles on open ground. Keep door and
        # elevation preferences, then advance toward the goal before widening.
        score = rank.cost + self.estimate(cell)
        if self.blocked_goals:
            # One break may affect multiple cells. Pending edits already
            # include their full cost, even before materializing the overlay.
            if isinstance(state, PendingEdit):
                proposal = state.proposal
                paid = (not self.blocked_goals.isdisjoint(proposal.before.dug)
                        or any(not self.blocked_goals.isdisjoint(cells) for _, cells in proposal.digs))
            else:
                paid = not self.blocked_goals.isdisjoint(state[1].dug)
            if not paid:
                score += self.search.moves.dig
        # Weighted searches already prefer progress. Keep their cheaper
        # arrival first on a tie. Never compare distinct terrain states.
        tie = (rank,) if self.closed is not None else (rank.openings, rank.height_changes, -rank.cost)
        if self.seen_cells is not None:
            # Unweighted search must still settle the cheapest state.
            # Change only the final tie before insertion order.
            tie = (*tie, self.search.window.detour_progress.favor_unseen and cell in self.seen_cells)
        if self.mixed:
            # On equal estimates, exhaust unmodified alternatives first.
            # A pending write already pays its cost but has no state yet.
            edited = isinstance(state, PendingEdit) or bool(state[1].dug or state[1].placed)
            tie = (edited, *tie)
        return (score, tie, next(self.sequence)), rank, state

    def run(self):
        low = None
        while self.queue:
            if self.search.exit_probe_done(low):
                break
            # All per-node terrain collectors have exited at this boundary.
            yield from self.search.pause()
            priority, rank, state = heappop(self.queue)
            if isinstance(state, PendingParkour):
                # A cheaper arrival supersedes all deferred work at this node.
                if self.ranks.get(state.node.state) is not rank:
                    continue
                if self.search.timed_out():
                    return self.search.budget_result()
                result = yield from self.parkour(state.node, state.landing, adaptive=state.adaptive)
                if result is not None:
                    return result
                continue
            if isinstance(state, PendingEdit):
                # Keep every competing predecessor until its own rays succeed.
                # Only proved arrivals participate in dominance and reconstruction.
                pending = state
                completed = pending.proposal.resulting_state()
                state = pending.proposal.destination, completed, pending.parent[2]
                if self.closed is not None and state in self.closed:
                    continue
                incumbent = self.ranks.get(state)
                if incumbent is not None and not rank < incumbent:
                    continue
                if self.search.exhausted():
                    return self.search.budget_result()
                edited = pending.proposal.resolve(completed)
                if edited is None or not edited[2]:
                    # A nominal anchor can disappear during the preceding digs
                    # or be hidden from this stance. Price the extra block before
                    # comparing the new arrival with other terrain states.
                    alternative = pending.proposal.with_foundation()
                    if alternative is not None:
                        price = _RouteRank(rank.cost + self.search.moves.place, rank.openings)
                        heappush(self.queue, self.queue_entry(alternative.destination, price,
                                                             PendingEdit(pending.parent, alternative)))
                if edited is None:
                    continue
                _, actions, confirmed = edited
                self.search.uncertain |= not confirmed
                if not confirmed and not self.optimistic:
                    continue
                self.record(pending.parent, state, rank, actions)
            elif rank is not self.ranks[state]:
                continue
            if self.detour_costs is not None:
                # Overlapping windows often revisit a whole enclosure. Prefer
                # new stances, but keep each origin for bounds and runout.
                cell = state[0]
                best = self.detour_costs.get(cell)
                if best is None or rank.cost < best:
                    self.detour_costs[cell] = rank.cost
                elif priority[0] == rank.cost + self.estimate(cell):
                    score, tie, serial = priority
                    # Move g + w*h toward w*(g + h) once. Cap the
                    # adjustment at one corner-to-corner walk so that a
                    # long approach cannot indefinitely defer a repeat.
                    progress = self.search.window.detour_progress
                    penalty = (self.window_diameter_cost if progress is not None and progress.favor_unseen
                               else min(rank.cost, self.window_diameter_cost))
                    extra = self.extra_weight * penalty
                    heappush(self.queue, ((score + extra, tie, serial), rank, state))
                    continue
            if self.search.exhausted():
                return self.search.budget_result()
            if self.closed is not None:
                self.closed.add(state)
            self.search.expanded += 1
            cell, edits, origin = state if self.using_states else (state, _NO_EDITS, self.search.graph.origin)
            if self.seen_cells is not None:
                self.seen_cells.add(cell)
            window = self.search_graph if origin == self.search.graph.origin else self.search_graph._with_origin(origin)
            if edits == _NO_EDITS and self.prefix_graph is not self.search_graph:
                graph = self.prefix_graph
            else:
                graph = window._with_edits(edits, self.search.support) if self.using_states else window
            is_start = state == self.initial
            entering = is_start and self.search.launch.entry_edge is not None
            try:
                track_goal = self.optimistic and self.search.accept_terrain is not None and not (edits.dug or edits.placed)
                with self.search.graph.blocks._track_missing_sections() if track_goal else nullcontext(()) as goal_missing:
                    matches, faces = graph.check_goal(
                        self.search_goal, cell, eye=self.search.launch.start_eye if is_start else None,
                        visibility_standing=self.search.launch.start_visibility_standing if is_start else None,
                        edge_pose=entering,
                    )
                    if track_goal and matches is None:
                        # Block-face goals resolve their target before testing the stance.
                        self.search.read_face_targets(self.search_goal, cell)
                terrain_match = matches is not False
                if (self.search_goal is not self.search.goal and not terrain_match
                        and (not self.search.optimistic_match or cell == self.search.required_foot)):
                    # An unobserved entity can keep the outcome unknown without justifying a request.
                    matches, _ = graph.check_goal(self.search.goal, cell, eye=self.search.launch.start_eye if is_start else None,
                                                  visibility_standing=self.search.launch.start_visibility_standing if is_start else None,
                                                  edge_pose=entering)
            except _VisibilityBudgetExhausted:
                return self.search.budget_result()
            if not entering and edits == _NO_EDITS and cell == self.search.required_foot and matches is False:
                # A different search window cannot give a conjunction a different required stance.
                self.search.foot_unmatched = True
                self.search.partial = None
                self.search.clipped = self.search.unresolved_exit = False
            if self.optimistic and matches is not False:
                if self.search.accept_terrain is None or (terrain_match and (yield from self.capture_frontier(
                        state, self.previous, self.ranks, using_states=self.using_states, goal_missing=goal_missing,
                ))):
                    return (yield from self.search.finish_without_route("unknown"))
                self.search.optimistic_match = True
            self.search.uncertain |= matches is None
            if (not self.optimistic and matches is True
                    and (not self.search.prove_across_windows or not self.search.window.require_edit or edits.dug or edits.placed)):
                nodes, actions, passages, turns = yield from self.search.route_to(state, self.previous, using_states=self.using_states,
                                                                edits_by_arrival=self.edits_by_arrival, ranks=self.ranks)
                return NavigationPlan(*self.search.args, "found", nodes, faces, rank.cost, self.search.expanded, actions, passages,
                                      water_turns=turns)

            if self.turn is not None and self.turn.ready(state, rank):
                turn, self.turn = self.turn, None
                proposal = yield from turn.approach(self.previous, self.closed)
                if proposal is not None:
                    return proposal

            if (self.search.exit_axes and not self.optimistic and not self.using_states
                    and self.search.settled_exit(cell)):
                nodes, _, _, turns = yield from self.search.route_to(state, self.previous)
                if self.search.timed_out():
                    return self.search.budget_result()
                # The confirmed pass checked the approach. It ends on
                # dry ground, including when the next move is a swim.
                candidate = NavigationPlan(*self.search.args, "partial", nodes, cost=rank.cost,
                                           expanded=self.search.expanded, water_turns=turns)
                if self.search.confined_drop(nodes) is None:
                    return candidate
                if low is None:
                    low = candidate

            node = Expansion(state, rank, cell, edits, origin, window, graph, is_start, entering)
            self.expand(node)
            if not entering:
                if self.allow_edits:
                    self.tower(node)
                # A recovery probe skips flight enumeration only. Retain
                # the graph's rise, drop and ladder prices in the receipt.
                if graph._parkour_chains is not None and not self.search.window.skip_jump_chains:
                    # A chain pays Manhattan distance plus at least one
                    # walk. Defer its physics until it can compete with
                    # cheaper moves, without counting a second expansion.
                    if self.closed is None:
                        (score, tie, serial), _, _ = self.queue_entry(cell, rank, state)
                        priority = score + self.search.moves.walk, tie, serial
                        heappush(self.queue, (priority, rank, PendingParkour(node)))
                    else:
                        # A weighted source estimate can exceed a child's
                        # priority. Generate before closing another state.
                        result = yield from self.parkour(node)
                        if result is not None:
                            return result
        # The quick exit check only sees ordinary outward steps. Compare
        # settled exits when the queue or the extra search credit runs out.
        result = yield from self.finish(low)
        if low is None or result is not None:
            return result
        partial = self.search.partial
        if partial is None or self.search.confined_drop(partial[0]) is not None:
            return self.search.exit_result(low)
        nodes, cost, passages, turns = partial
        return NavigationPlan(*self.search.args, "partial", nodes, cost=cost, expanded=self.search.expanded,
                              passages=passages, water_turns=turns)

    def record(self, state, arrival, rank, actions):
        if actions:
            self.edits_by_arrival[arrival] = actions
        elif self.using_states:
            self.edits_by_arrival.pop(arrival, None)
        self.previous[arrival] = state
        self.ranks[arrival] = rank

    def relax(self, state, neighbor, arrival, rank, actions):
        if self.closed is not None and arrival in self.closed:
            return
        self.record(state, arrival, rank, actions)
        heappush(self.queue, self.queue_entry(neighbor, rank, arrival))

    def open_water(self, cell):
        x, y, z = cell
        blocks = self.prefix_graph.blocks
        water = blocks.terrain.still_water
        return water(cell) is True or (water((x, y - 1, z)) is True and is_dry_air(blocks, cell))

    def shallow_arrivals(self, node):
        # Only an exact match can enter the queue. It will finish at the
        # normal goal check, never become a stand for another step or exit.
        prices = self.search.moves
        defer = self.search.launch.defer_walk_edge
        terrain = node.graph.blocks.terrain
        for landing, span in terrain.shallow_targets(node.cell, self.shallow_bounds, _HORIZONTAL_STEPS):
            if not self.search_goal.matches_cell(landing):
                continue
            cost = prices.down + (span - 1) * prices.walk + span * prices.water_penalty
            rank = _RouteRank(node.rank.cost + cost)
            if landing in self.ranks and self.ranks[landing] <= rank:
                continue
            edge = node.graph.edge(node.cell, landing, shallow_arrival=True)
            if edge is None:
                self.search.optimistic_match = True
                if self.search.accept_terrain is not None:
                    self.missing_arrivals.append((node.cell, landing))
            elif edge and not (defer and defer(node.graph, node.cell, landing)):
                self.relax(node.state, landing, landing, rank, ())

    def expand(self, node: Expansion):
        state, rank, cell, edits, origin = node.state, node.rank, node.cell, node.edits, node.origin
        graph, window, is_start, entering = node.graph, node.window, node.is_start, node.entering
        edge_start = self.search.launch.ascent_start if is_start else None
        x, y, z = cell
        recentered = None
        may_continue = ((not self.search.window.require_edit or edits.dug or edits.placed)
                        and (self.search.preferred_exits is None or self.search.preferred_exits.get(origin) == cell))
        distance = self.search.proof_metric(cell) if self.search.proof_metric is not None and may_continue else None
        # Before an edit receipt, ordinary search already had the chance to continue without edits.
        # A previously proved exit may be used after an edit when the suffix is still viable.
        progressing = distance is not None and distance < min(self.search.proof_start_distance, self.search.proof_metric(origin))
        # During a full detour search the same (cell, edits, origin) has
        # the same successors regardless of how often the path moved away
        # from the goal. Rank dominance and the search budget bound cycles.
        can_handoff = distance is not None and (
            self.search.window.detour or (cell not in self.search.window.window_origins and progressing))
        # A spent overlay still has ordinary successors. Only a remaining
        # action can make a dominated step reach a different terrain state.
        dig_limit = graph.rules.max_digs
        can_dig = self.search.dig_enabled and (dig_limit is None or edits.dig_count < dig_limit)
        can_place = len(edits.placed) < self.search.place_count
        wet_entry = is_start and self.search.wading_start
        if (self.shallow_bounds is not None and not entering
                and not (is_start and (wet_entry or self.search.traversal_start or self.search.tread_start))):
            self.shallow_arrivals(node)
        can_edit = self.allow_edits and self.search.can_edit and not (entering or wet_entry) and (can_dig or can_place)
        for dx, dz in _ENTRY_STEPS if entering else self.search.moves.directions:
            for neighbor, stride, cost in self.neighbor_moves(graph, cell, dx, dz, entering):
                dy = neighbor[1] - y
                if dy == 1 and (cell, neighbor) in self.search.launch.used_ascents:
                    continue
                next_state = (neighbor, edits, origin) if self.using_states else neighbor
                if stride == 1 and graph._parkour_chains is not None and dy:
                    cost = self.search.moves.price_landing(graph, cell, neighbor, cost)
                if self.search.graph.rules._ordinary_steps_only:
                    extra = graph._region_step_cost(cell, neighbor)
                    if extra is None:
                        continue
                    cost += extra
                candidate = rank.cost + cost
                can_edit_step = (can_edit and not (dx and dz) and stride == 1
                                 and (dy in (0, 1) or (dy == -1 and can_dig)))
                can_open = not (entering or wet_entry) and (
                    neighbor in self.search.pressure_doors or graph.possible_passage_click(neighbor))
                can_take_exit = can_handoff and graph._window_clips_edge(cell, neighbor, dx, dz)
                old_rank = self.ranks.get(next_state)
                if not (can_edit_step or can_take_exit or can_open) and old_rank is not None and candidate > old_rank.cost:
                    continue
                # A preserved rise or drop needs its own landing and release frames.
                previous = None if self.using_states or self.search.outside_window else self.previous[state]
                next_rank = rank.walk(candidate, graph, dy, cell, neighbor, previous)
                ranked = old_rank is None or next_rank < old_rank
                if not (ranked or can_edit_step or can_take_exit or can_open):
                    continue
                edge = self.search.walk_edge(graph, cell, neighbor, first=is_start)
                self.search.uncertain |= edge is None
                if (edge is None and self.search.accept_terrain is not None and not self.optimistic
                        and self.collect_unedited and not (edits.dug or edits.placed)
                        and (self.search.outside_window or any(
                            plate == neighbor for plate, _ in self.search.graph.rules.pressure_passages
                        ))):
                    self.unknown_steps[state, neighbor] = cell
                actions = ()
                if edge is False and can_open:
                    opened = window._passage_step(graph, cell, neighbor, edits, self.search.support,
                                                  self.search.launch.start_eye if is_start else None, edge_start)
                    self.search.uncertain |= opened is not None and not opened[2]
                    if opened is not None and (self.optimistic or opened[2]):
                        updated, action, confirmed_opening = opened
                        edge = True if confirmed_opening else None
                        actions = (action,)
                        next_state = neighbor, updated, origin
                        next_rank = _RouteRank(candidate, rank.openings + 1)
                        old_rank = self.ranks.get(next_state)
                        ranked = old_rank is None or next_rank < old_rank
                if edge is False and can_take_exit:
                    exit_edge = self.search.walk_edge(graph, cell, neighbor, first=is_start, bounded=False)
                    self.search.uncertain |= exit_edge is None
                    if exit_edge is True:
                        if recentered is None:
                            recentered = graph._with_origin(cell)
                        # The same exit must also fit the new window.
                        if self.search.walk_edge(recentered, cell, neighbor, first=is_start) is True:
                            edge = True
                            next_state = neighbor, edits, cell
                            old_rank = self.ranks.get(next_state)
                            ranked = old_rank is None or next_rank < old_rank
                if edge is False and can_edit_step:
                    eye = self.search.launch.start_eye if is_start else None
                    proposal = window._prepare_edit(
                        graph, cell, neighbor, edits, self.search.support, eye, self.search.resources.can_dig,
                        self.search.place_count, edge_start, self.search.launch.placements,
                        clear_runout=dy == -1 and not graph.allow_short_descent)
                    if dy != -1 or not graph.allow_short_descent:
                        if proposal is not None:
                            self.enqueue_edit(state, proposal, candidate, rank)
                        continue
                    # The short descent's proof determines whether we also
                    # have to price an extended runout. Resolve that choice now.
                    edited = None if proposal is None else proposal.resolve()
                    if edited is None or not edited[2]:
                        # A bounded descent can keep an observed wall beyond the landing.
                        extended = window._edit_step(graph, cell, neighbor, edits, self.search.support, eye, self.search.resources.can_dig,
                                                     self.search.place_count, edge_start, self.search.launch.placements, clear_runout=True)
                        if extended is not None and (edited is None or extended[2]):
                            edited = extended
                    if edited is None:
                        continue
                    updated, actions, edit_confirmed = edited
                    self.search.uncertain |= not edit_confirmed
                    if not edit_confirmed and not self.optimistic:
                        continue
                    candidate += sum(self.search.moves.edit_price(action) for action in actions)
                    next_state = neighbor, updated, origin
                    next_rank = _RouteRank(candidate, rank.openings)
                    old_rank = self.ranks.get(next_state)
                    ranked = old_rank is None or next_rank < old_rank
                elif edge is False or (edge is None and not self.optimistic):
                    continue
                if not ranked:
                    continue
                # A missing bank can justify a request. Known open water
                # cannot be a speculative dry stand between the banks.
                if (edge is None and self.search.water and self.search.unresolved_exit
                        and not (self.using_states or wet_entry) and self.open_water(neighbor)):
                    continue
                self.relax(state, neighbor, next_state, next_rank, actions)

    def enqueue_edit(self, state, proposal, cost, rank):
        if proposal.digs:
            cost += sum(self.search.moves.edit_price(action) for action, _ in proposal.digs)
        if proposal.placements:
            cost += len(proposal.placements) * self.search.moves.place
        priority = _RouteRank(cost, rank.openings)
        heappush(self.queue, self.queue_entry(proposal.destination, priority, PendingEdit(state, proposal)))

    def tower(self, node: Expansion):
        state, rank, cell, edits, origin = node.state, node.rank, node.cell, node.edits, node.origin
        graph, window, is_start = node.graph, node.window, node.is_start
        tower = self.search.tower_step(window, graph, cell, edits, first=is_start)
        if tower is not None:
            updated, actions, confirmed = tower
            self.search.uncertain |= not confirmed
            if not confirmed and not self.optimistic:
                return
            neighbor = actions[-1]._tower_landing
            next_state = neighbor, updated, origin
            candidate = rank.cost + self.search.moves.tower_price(actions)
            next_rank = _RouteRank(candidate, rank.openings)
            if next_state not in self.ranks or next_rank < self.ranks[next_state]:
                self.relax(state, neighbor, next_state, next_rank, actions)

    def parkour(self, node: Expansion, landing=None, *, adaptive=False):
        graph, cell, rank = node.graph, node.cell, node.rank
        walk = self.search.moves.walk

        def proposal(pad, longer):
            steps = abs(pad[0] - cell[0]) + abs(pad[2] - cell[2])
            cost = rank.cost + (steps + (2 if longer else 1)) * walk
            state = (pad, node.edits, node.origin) if self.using_states else pad
            return state, _RouteRank(cost, rank.openings)

        def defer(pad, longer):
            state, candidate = proposal(pad, longer)
            if state not in self.ranks or candidate < self.ranks[state]:
                priority, _, _ = self.queue_entry(pad, candidate, state)
                heappush(self.queue, (priority, rank, PendingParkour(node, pad, longer)))

        if landing is None:
            # The pad's actual distance and remaining estimate can price it
            # out of contention even when the source looked promising.
            pads = yield from graph.parkour_steps(cell, self.search.expired, self.search.pause)
            for pad in pads:
                defer(pad, False)
        else:
            state, candidate = proposal(landing, adaptive)
            if self.closed is not None and state in self.closed:
                return
            if state in self.ranks and self.ranks[state] <= candidate:
                return
            chains = yield from graph.parkour_steps(cell, self.search.expired, self.search.pause,
                                                    adaptive=adaptive, destination=landing)
            if landing in chains:
                self.relax(node.state, landing, state, candidate, ())
            elif not adaptive:
                defer(landing, True)
        if self.search.timed_out():
            return self.search.budget_result()

    def neighbor_moves(self, graph, cell, dx, dz, entering):
        prices = self.search.moves
        if self.search.wading_start and cell == self.search.start:
            if dx and dz:
                return
            x, y, z = cell
            # A rounded bank contact is usable along the bank normal only.
            # Match the lateral bound. A backward departure can clear the face.
            eye = self.search.launch.start_eye
            if eye is not None:
                u, v = eye[0] - x - .5, eye[2] - z - .5
                if abs(u * dz - v * dx) > .20:
                    return
            for span in range(1, graph.rules.search_radius + 1):
                surface = x + span * dx, y, z + span * dz
                if graph.blocks.terrain.still_water(surface) is not True:
                    cost = prices.up + (span - 1) * prices.walk + span * prices.water_penalty
                    yield (surface[0], y + 1, surface[2]), span, cost
                    break
            return
        if not (dx and dz or entering or prices.ordinary):
            yield from self.direction_moves(graph, cell, dx, dz)
            return
        candidates = prices.local_steps(dx and dz, entering)
        x, y, z = cell
        for dy, stride, cost in candidates:
            yield (x + stride * dx, y + dy, z + stride * dz), stride, cost

    def direction_moves(self, graph, cell, dx, dz):
        strides = self.strides if graph.allow_parkour else self.search.moves.steps
        prices = self.search.moves

        def extent(tx, tz):
            return graph.rules.search_radius + tx * (graph.origin[0] - cell[0]) + tz * (graph.origin[2] - cell[2])

        span = None
        if graph.allow_water:
            limit = extent(dx, dz)
            span, missing = graph.blocks.terrain._water_surface_scan(cell, dx, dz, limit + 1)
            if span == -1:
                self.search.unresolved_exit = True
                # Only a gap in the observations can suggest a missing bank.
                # Leave room for braking and let the normal edge check find
                # missing sections or reject a known obstruction.
                if (missing is not None and missing < limit and self.search.accept_terrain is not None
                        and not self.using_states):
                    strides = prices.water_steps(strides, missing)
            if span is not None:
                strides = prices.water_steps(strides, span)
        if (span is None and not self.using_states and not self.search.can_edit and graph.allow_gap
                and not graph.rules.pressure_passages and graph.plain_approach(cell, dx, dz)):
            strides = self.plain_strides
        yield from graph._moves_toward(cell, dx, dz, strides, prices.up, prices.down, prices.walk)
        if span is not None:
            end = limit if span == -1 else min(span - 1, limit)
            for landing, length in self.banks.landings(graph, cell, dx, dz, end, extent, self.search.expired):
                yield landing, length, length * (prices.walk + prices.water_penalty)

    def capture_frontier(self, state, previous, ranks, *, using_states, exit_to=None, goal_missing=(),
                         observation_only=False, clipped_observation=False):
        if self.search.stance is None:
            return self.search.capture_start_frontier()
        path = []
        while state is not None:
            yield from self.search.pause()
            cell, edits, _ = state if using_states else (state, _NO_EDITS, self.search.graph.origin)
            path.append((cell, ranks[state].cost, edits))
            state = previous[state]
        nodes, costs, edits_by_node = zip(*reversed(path))
        steps = nodes if exit_to is None else (*nodes, exit_to)
        approach = 0
        for index, (source, destination) in enumerate(pairwise(steps)):
            yield from self.search.pause()
            edits = edits_by_node[min(index + 1, len(nodes) - 1)]
            if edits.dug or edits.placed:
                # Replay the first vertical edit against the unmodified
                # column. A terrain request never includes a projected step.
                if (not self.optimistic or edits_by_node[index] != _NO_EDITS
                        or destination != (source[0], source[1] + 1, source[2])):
                    return False
                with self.search.graph.blocks._track_missing_sections() as missing:
                    tower = self.search.tower_step(self.search_graph, self.prefix_graph,
                                                   source, _NO_EDITS, first=index == 0)
                if tower is None or tower[2] or not missing:
                    return False
                return bool(self.search.accept_terrain(
                    _TerrainFrontier(nodes[:approach + 1], costs[approach], frozenset(missing))))
            # Request terrain beyond a provable opening, but approach only
            # as far as the live terrain permits with the door still closed.
            graph = self.search_graph._with_edits(edits, None) if edits.opened else self.prefix_graph
            before = edits_by_node[index]
            first = index == 0
            with self.search.graph.blocks._track_missing_sections() as missing:
                if before.opened != edits.opened:
                    opening = self.search.graph._passage_step(
                        self.search_graph._with_edits(before, None), source, destination, before, None,
                        self.search.launch.start_eye if first else None, self.search.launch.ascent_start if first else None,
                    )
                    if opening is None:
                        return False
                    edge = (self.search.walk_edge(graph, source, destination, first=first) if opening[2] else None)
                else:
                    edge = self.search.walk_edge(graph, source, destination, first=first, bounded=index < len(nodes) - 1)
            if edge is not True:
                if edge is not None or not missing:
                    return False
                if observation_only:
                    if clipped_observation and (index != len(nodes) - 1
                                                or graph.walk_stance(source) is not True):
                        return False
                    # A real missing section, not an executable or waiting prefix.
                    section = next((key for key in sorted(missing)
                                    if not self.search.graph.blocks._section_observed(key)
                                    and self.search.graph.blocks._requestable_column(tuple(a << 4 for a in key)) is not None), None)
                    return bool(section is not None and self.search.accept_terrain(
                        _TerrainFrontier((self.search.start,), Fraction(0), frozenset({section}),
                                         observation_only=True, clipped_observation=clipped_observation)))
                return bool(self.search.accept_terrain(
                    _TerrainFrontier(nodes[:approach + 1], costs[approach], frozenset(missing), exit_to)))
            if not edits.opened:
                approach = min(index + 1, len(nodes) - 1)
        return bool(goal_missing and self.search.accept_terrain(
            _TerrainFrontier(nodes[:approach + 1], costs[approach], frozenset(goal_missing))))

    def partial_route(self, state, cost):
        nodes, _, passages, turns = yield from self.search.route_to(
            state, self.previous, using_states=self.using_states, edits_by_arrival=self.edits_by_arrival)
        self.search.partial = nodes, cost, passages, turns

    def approach_turn(self, state):
        """Use one verified path to a known exit, never a closer dead end."""
        search = self.search
        path = []
        while state is not None:
            yield from search.pause()
            if search.timed_out():
                return search.budget_result()
            path.append(state)
            state = self.previous[state]
        if len(path) < 3 or not search.graph.dry_steps(path, level=False):
            return
        path.reverse()
        turn = min(path[1:-1], key=search.exit_metric)
        if not search.advancing_cell(turn):
            return
        prefix = tuple(path[:path.index(turn) + 1])
        if (yield from search.opens_window(prefix)):
            return NavigationPlan(*search.args, "partial", prefix,
                                  cost=self.ranks[turn].cost, expanded=search.expanded)
        if search.timed_out():
            return search.budget_result()

    def check_landing(self, search, source, plan, *, turn, final=False):
        """Keep incomplete probes inconclusive. Only a closed landing rules out the route."""
        result = yield from self.run()
        future = self.search
        search.expanded = future.expanded
        if search.timed_out():
            return search.budget_result()
        if result is not None:
            return replace(plan, expanded=search.expanded)
        if future.partial or source in self.ranks or future.clipped or (final and (future.uncertain or future.unresolved_exit)):
            return None
        approach = (yield from self.approach_before_drop(search, plan, source)) if turn else None
        if search.timed_out():
            return search.budget_result()
        status = "unknown" if future.uncertain else "range_limited"
        return (yield from search.finish_without_route(status, approach=approach))

    def approach_before_drop(self, search, plan, source):
        """Spend only unused landing credit on one reversible turn above the pocket."""
        lip = plan.nodes.index(source)
        if not lip or self.search.exhausted():
            return
        turn = min(plan.nodes[1:lip + 1], key=search.exit_metric)
        prefix = plan.nodes[:plan.nodes.index(turn) + 1]
        if (not search.advancing_cell(turn) or not search.graph.dry_steps(prefix, level=False)
                or not search.window.window_origins.isdisjoint(prefix[1:])):
            return
        if (yield from search.opens_window(prefix, limit=self.search.limit, avoid=self.ranks)):
            cost = sum(search.ordinary_cost(a, b) for a, b in pairwise(prefix))
            return NavigationPlan(*search.args, "partial", prefix, cost=cost, expanded=search.expanded)

    def unresolved_boundary(self):
        search = self.search
        if (self.optimistic or not search.outside_window or search.accept_terrain is None
                or search.window.clipped_unknown is None or not search.clipped
                or not search.water or search.wading_start):
            return False
        if search.unresolved_exit:
            return True
        return self.outside_publication()

    def outside_publication(self):
        search = self.search
        # Only a disjoint rectangle rules out every possible match.
        # Publication bounds use chunk coordinates, including both ends.
        bounds = search.graph.blocks.published_bounds
        if not search.uncertain or bounds is None or not isinstance(search.goal.goal, (NearXZGoal, XZGoal)):
            return False
        left, right, near, far = search.goal_bounds._horizontal_extent()
        x0, x1, z0, z1 = bounds
        return right >> 4 < x0 or left >> 4 > x1 or far >> 4 < z0 or near >> 4 > z1

    def can_observe_boundary(self):
        """Replay the first uncertain edges that a speculative route could expose."""
        search = self.search
        coverage = search.window.section_coverage
        # Leave a tight allowance to the normal pass instead of rechecking
        # more edges than there are expansions left.
        if coverage is None or search.limit is not None and len(self.unknown_steps) > search.limit - search.expanded:
            return True
        for (state, neighbor), source in self.unknown_steps.items():
            yield from search.pause()
            if search.timed_out():
                return True
            if self.open_water(neighbor):
                continue
            # A cheaper speculative step to a known cell could change the
            # first missing section on the way to a new exit. Include it too.
            with self.prefix_graph.blocks._track_missing_sections() as missing:
                edge = search.walk_edge(self.prefix_graph, source, neighbor, first=state == self.initial)
            if edge is not None:
                return True
            if missing:
                announced, approach = coverage(source, missing)
                if announced and self.outside_publication():
                    # Only observe the first missing section. Its route
                    # can lead away from the goal and cannot authorize input.
                    if (yield from self.capture_frontier(
                            state, self.previous, self.ranks, using_states=self.using_states,
                            exit_to=neighbor, observation_only=True)):
                        return False
                if announced or approach:
                    return True
        return False

    def ranked_exits(self):
        """Probe settled walk cells in winner order, excluding pending descent proposals."""
        exits = []
        pending = {cell for _, rank, cell in self.queue
                   if isinstance(cell, tuple) and self.ranks.get(cell) is rank}
        for cell, rank in self.ranks.items():
            yield from self.search.pause()
            if cell in pending:
                continue
            if self.search.timed_out():
                return None
            heappush(exits, (self.search.distance_to_goal(cell), rank.cost, rank.openings, cell))
        return (heappop(exits)[-1] for _ in range(len(exits)))

    def finish(self, low=None):
        # Observe the bank without lending an unconfirmed landing to a speculative route.
        for bank, landing in self.missing_arrivals if low is None else ():
            yield from self.search.pause()
            if self.search.timed_out():
                return self.search.budget_result()
            with self.prefix_graph.blocks._track_missing_sections() as missing:
                edge = self.prefix_graph.edge(bank, landing, shallow_arrival=True)
            if edge is None and missing and (yield from self.capture_frontier(
                    bank, self.previous, self.ranks, using_states=False, goal_missing=missing)):
                return (yield from self.search.finish_without_route("unknown"))
        # The first fully confirmed pass has every reachable no-edit state.
        # Keep its native predecessors for follow without probing all the
        # stopping poses on the way to an otherwise complete route.
        if self.search.follow_point is not None and not self.optimistic and self.collect_unedited:
            self.search.follow_search = self.prefix_graph, self.ranks, self.previous, self.using_states, self.edits_by_arrival
        if self.search.prove_across_windows:
            return NavigationPlan(*self.search.args, "unknown" if self.search.uncertain else "unreachable", expanded=self.search.expanded)
        if (self.search.window.window_origins is None or self.search.foot_unmatched
                or self.search.partial is not None or not (self.collect_unedited or self.optimistic)):
            return None
        if self.search.timed_out():
            return self.search.budget_result()
        if self.search.distance_to_goal is None:
            metric_goal = self.search.terrain_goal or self.search.goal
            self.search.origin_distance = self.search.graph._window_metric(metric_goal)
            self.search.distance_to_goal = (self.search.origin_distance if self.search.start == self.search.graph.origin
                                else self.search.graph._window_metric(metric_goal, start=self.search.start))
        if self.search.distance_to_goal is None or self.search.origin_distance is None:
            return None
        origin_limit = self.search.origin_distance(self.search.graph.origin)
        progress_limit = min(self.search.distance_to_goal(self.search.graph.origin), self.search.distance_to_goal(self.search.start))
        # A bounded search may stop at an otherwise usable edge. Check its
        # observed geometry without adding the edge to the route.
        best = best_state = side_exit = None
        unknown_exits = []
        side_clipped = []
        side_observation = (not self.optimistic and not self.allow_edits and self.search.stance is True
                            and self.search.accept_terrain is not None and self.search.graph.rules.prefer_feasible_ordinary
                            and isinstance(self.search.goal.goal, FootGoal) and not self.search.graph._in_horizontal_bounds(self.search.goal.goal.position)
                            and not (self.search.graph.rules.allow_open_doors or self.search.graph.rules.open_passages
                                     or self.search.graph.rules.pressure_passages or self.search.graph.rules.allow_swimming
                                     or self.search.graph.rules.max_digs or self.search.graph.rules.max_placements))
        ordered = (not self.optimistic and not self.using_states and not self.search.can_edit
                   and self.search.launch.defer_walk_edge is None)
        states = (yield from self.ranked_exits()) if ordered else self.ranks
        if states is None:
            return self.search.budget_result()
        fallback = None if low is None else (low.nodes, low.cost, low.passages, low.water_turns)
        for state in states:
            rank = self.ranks[state]
            yield from self.search.pause()
            if self.search.timed_out():
                return self.search.budget_result()
            cell, edits, _ = state if self.using_states else (state, _NO_EDITS, self.search.graph.origin)
            if edits.dug or edits.placed:
                continue
            if self.optimistic and not edits.opened and cell in self.search.confirmed:
                continue
            y = cell[1]
            distance = self.search.distance_to_goal(cell)
            if fallback is not None and distance >= progress_limit:
                break
            graph = self.search_graph._with_edits(edits, self.search.support) if edits.opened else self.prefix_graph
            # Once both kinds of boundary are known, a non-advancing
            # source can only offer a side turn or a closer observation.
            saturated = (distance >= progress_limit and self.search.unresolved_exit and self.search.clipped
                         and not side_observation and (side_exit is not None or not ordered or not self.search.exit_axes))
            if saturated and (self.search.accept_terrain is None or not self.collect_unedited):
                continue
            first = state == self.initial
            entering = self.search.launch.entry_edge is not None and first
            for dx, dz in _ENTRY_STEPS if entering else self.search.moves.directions:
                for neighbor, _, _ in self.neighbor_moves(graph, cell, dx, dz, entering):
                    if saturated and self.search.distance_to_goal(neighbor) >= progress_limit:
                        continue
                    dy = neighbor[1] - y
                    if (dy == 1 and (cell, neighbor) in self.search.launch.used_ascents
                            or not graph._window_clips_edge(cell, neighbor, dx, dz)
                            or self.search.walk_edge(graph, cell, neighbor, first=first) is not False):
                        continue
                    exit_edge = self.search.walk_edge(graph, cell, neighbor, first=first, bounded=False)
                    if exit_edge is False:
                        continue
                    if self.optimistic or exit_edge is None:
                        if self.search.graph.rules.search_radius > 0:
                            self.search.unresolved_exit |= not self.optimistic or self.search.distance_to_goal(neighbor) < progress_limit
                            if self.search.accept_terrain is not None and self.collect_unedited:
                                candidate = (self.search.distance_to_goal(neighbor), rank.cost, cell, neighbor, state)
                                if candidate[0] < progress_limit:
                                    unknown_exits.append(candidate)
                                elif (side_observation and abs(dy) <= 1
                                      and abs(neighbor[0] - cell[0]) + abs(neighbor[2] - cell[2]) == 1
                                      and graph.walk_stance(cell) is True):
                                    # The clipped edge is outside the bounded
                                    # unknown_steps collection, but its source
                                    # is a verified stance in this window.
                                    side_clipped.append(candidate)
                    else:
                        self.search.clipped = True
                        if (side_exit is None and ordered and self.search.exit_axes
                                and not self.search.window.skip_jump_chains
                                and self.search.start == graph.origin
                                and isinstance(self.search.goal.goal, (NearXZGoal, XZGoal))
                                and abs(dy) <= 1 and not graph._in_horizontal_bounds(neighbor)
                                and abs(neighbor[0] - cell[0]) + abs(neighbor[2] - cell[2]) == 1):
                            side_exit = state
                        # Mid-window replans must also pass the origin-only execution recheck.
                        if (distance < progress_limit and cell not in self.search.window.window_origins
                                and (self.search.start == self.search.graph.origin or self.search.origin_distance(cell) < origin_limit)):
                            if ordered:
                                yield from self.partial_route(state, rank.cost)
                                if not self.search.exit_axes or self.search.confined_drop(self.search.partial[0]) is None:
                                    return
                                # Search only the remaining already-ranked exits.
                                # Keep the first usable descent if none is safer.
                                if fallback is None:
                                    fallback = self.search.partial
                                break
                            candidate = (distance, rank.cost, rank.openings, cell)
                            if best is None or candidate < best:
                                best = candidate
                                best_state = state
                else:
                    continue
                break
        if fallback is not None:
            self.search.partial = fallback
        elif best is not None:
            yield from self.partial_route(best_state, best[1])
        else:
            if ordered and (shelf := (yield from shelf_exit(self, progress_limit))) is not None:
                return shelf
            for (state, neighbor), cell in self.unknown_steps.items():
                yield from self.search.pause()
                distance = self.search.distance_to_goal(neighbor)
                if distance < progress_limit:
                    unknown_exits.append((distance, self.ranks[state].cost, cell, neighbor, state))
            accepted = False
            for _, _, _, neighbor, state in sorted(unknown_exits, key=lambda item: item[:4]):
                if (yield from self.capture_frontier(state, self.previous, self.ranks, using_states=self.using_states,
                                                exit_to=neighbor)):
                    accepted = True
                    if self.search.outside_window:
                        return (yield from self.search.finish_without_route("unknown"))
                    break
            # A usable detour can begin sideways or uphill. Only examine
            # first unknown edges from the verified graph, without movement.
            if not accepted and side_observation:
                sides = ((self.search.distance_to_goal(neighbor), self.ranks[state].cost, cell, neighbor, state)
                         for (state, neighbor), cell in self.unknown_steps.items()
                         if self.search.distance_to_goal(neighbor) >= progress_limit)
                for _, _, _, neighbor, state in sorted(sides, key=lambda item: item[:4])[:32]:
                    if self.search.timed_out():
                        return self.search.budget_result()
                    if (yield from self.capture_frontier(state, self.previous, self.ranks, using_states=self.using_states,
                                                    exit_to=neighbor, observation_only=True)):
                        return (yield from self.search.finish_without_route("unknown"))
                # Preserve existing in-window observation priority. A
                # sideways clipped edge can only request actual terrain;
                # never adopt its unknown direction as a route.
                for _, _, _, neighbor, state in sorted(side_clipped, key=lambda item: item[:4])[:32]:
                    if self.search.timed_out():
                        return self.search.budget_result()
                    if (yield from self.capture_frontier(state, self.previous, self.ranks, using_states=self.using_states,
                                                    exit_to=neighbor, observation_only=True,
                                                    clipped_observation=True)):
                        return (yield from self.search.finish_without_route("unknown"))
            # Only the best confirmed side exit competes with speculation.
            # A real observation opportunity or an advancing exit wins first.
            if side_exit is not None and self.search.unresolved_exit and self.search.uncertain:
                approach = yield from self.approach_turn(side_exit)
                if approach is not None:
                    if approach.status == "budget":
                        return approach
                    return (yield from self.search.finish_without_route("unknown", approach=approach))
            # The goal lies outside this window and all observed exits
            # have been tried. A speculative pass can only offer a new
            # frontier by crossing a first unresolved edge to a new cell.
            if self.unresolved_boundary():
                for _, neighbor in self.unknown_steps:
                    yield from self.search.pause()
                    if self.search.timed_out():
                        return self.search.budget_result()
                    if neighbor not in self.ranks and not self.open_water(neighbor):
                        break
                else:
                    return (yield from self.search.finish_without_route("unknown"))
                if not (yield from self.can_observe_boundary()):
                    return (yield from self.search.finish_without_route("unknown"))
        if not self.optimistic:
            self.search.confirmed = ({cell for cell, edits, _ in self.ranks if edits == _NO_EDITS} if self.using_states else self.ranks.keys())
