"""Plan cooperatively within one action and reject stale terrain, poses and edit evidence."""

from __future__ import annotations

from ._navigation_detour import probe_side_detour
from ._navigation_search import DetourProgress, SearchLaunch, SearchWindow, StandingSearch
from contextlib import closing
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from itertools import pairwise
from time import perf_counter_ns
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .movement import Movement
    from ._navigation_attempt import NavigationBudget

from ._route_contracts import _NO_EDIT_RESOURCES, _EditResources, _FollowNearState, _StandingNearState
from ._route_execution import DetourPath, RouteCandidate, _FollowSearchEvidence, selected_walk_reads
from ._route_recovery import route_capabilities, window_capabilities
from ._route_motion import _WATER_MIN_TICKS
from ._route_state import (
    EditState,
    RouteTarget, RouteWorld,
)
from ._water_terrain import _SurfaceSwim, _WadingShore, _WaterShore
from .navigation import Cell, NavigationPlan, NavigationRules, NearXZGoal, _matches_by_cell
from ._navigation_goals import _GoalBounds, PlacementProbe, _VisibilityScanBudget, _is_gap_jump, _water_crossing_span
from ._navigation_edits import _TerrainFrontier


@dataclass(slots=True)
class TerrainObservations:
    """Action-wide request history. A refused observation cannot spin across replans."""

    clipped: set[Cell] = field(default_factory=set)
    side_used: bool = False

    def allows(self, frontier: _TerrainFrontier) -> bool:
        if frontier.clipped_observation:
            return len(self.clipped) < 4 and self.clipped.isdisjoint(frontier.sections)
        return not self.side_used

    def reserve(self, frontier: _TerrainFrontier) -> None:
        if frontier.observation_only:
            if frontier.clipped_observation:
                self.clipped.update(frontier.sections)
            else:
                self.side_used = True


@dataclass(frozen=True, slots=True)
class SearchHistory:
    used_ascents: frozenset
    deferred_walk: Callable | None
    probe_detour: bool = False
    detour: DetourProgress = field(default_factory=DetourProgress)


@dataclass(slots=True)
class SearchJob:
    """One cooperative search. A forecast and its eventual driver share the same work."""

    steps: Generator[None, None, RouteCandidate | None]
    staged: bool
    detour: DetourProgress
    done: bool = False
    deferred_approach: bool = False
    result: RouteCandidate | None = None

    def advance(self) -> bool:
        """Run one slice and report whether more work remains."""
        if self.done:
            return False
        try:
            next(self.steps)
        except StopIteration as end:
            self.done = True
            self.result = end.value
            return False
        return True

    def close(self):
        self.steps.close()
        self.done = True


@dataclass(slots=True, kw_only=True)
class RouteSearch:
    # Search has no action writer, route cursor, or input/release state.
    actor: Movement
    world: RouteWorld
    target: RouteTarget
    budget: NavigationBudget
    slice_ns: int
    edit_resources: _EditResources | None
    plan_rules: NavigationRules
    edits: EditState
    visibility_standing: Callable[[],bool]
    visibility_budget: _VisibilityScanBudget

    def recheck_window(self, current, goal):
        """A settled replan can see beyond a clipped goal's nearest column."""
        origins = self.world.window_origins
        if (origins is None or len(origins) < 2 or current in origins
                or self.edit_resources is not None or self.target.follow_wake is not None
                or self.target.pickup is not None or not isinstance(goal.goal, NearXZGoal)):
            return
        graph = self.world.graph
        x, z = goal.goal.position
        radius = graph.rules.search_radius
        ox, _, oz = graph.origin
        if not max(abs(x - ox), abs(z - oz)) > radius >= max(abs(x - current[0]), abs(z - current[2])):
            return
        projected = min(ox + radius, max(ox - radius, x)), min(oz + radius, max(oz - radius, z))
        if (goal.goal._contains_column(projected)
                and (x - current[0])**2 + (z - current[2])**2 < (x - ox)**2 + (z - oz)**2):
            self.world.advance_window(current)

    def search_rules(self):
        if self.edits.digs or self.edits.placements or self.world.graph.shared_passages:
            return replace(
                self.world.rules,
                max_digs=None if self.world.rules.max_digs is None else self.world.rules.max_digs - self.edits.digs,
                max_placements=None
                if self.world.rules.max_placements is None
                else self.world.rules.max_placements - self.edits.placements,
                open_passages=tuple(
                    cell for cell in self.world.rules.open_passages if cell not in self.world.graph.shared_passages
                ),
            )
        return self.world.rules

    def water_entry_fits(self, shore):
        reserve = _WATER_MIN_TICKS
        if isinstance(shore, _SurfaceSwim):
            # Reserve steering and braking time beyond the short crossing minimum.
            reserve = max(reserve, 9 * shore.span + 40 if shore.ice_runout else 6 * shore.span + 20)
        if isinstance(shore, _WadingShore):
            if shore.deep is None:
                # Approach, then settle at the lip, rise and brake on land.
                # A level bed needs no submerge or swimming transition.
                return self.budget.fits(9 * (len(shore.depths) - 1) + 32)
            shallow = shore.depths.count(1) + shore.depths.count(2)
            reserve = 80 + 9 * shallow + 5 * shore.depths.count(3)
        return self.budget.fits(reserve)

    def forecast_step(self, graph, source, landing):
        """A forecast has centered starts without live contact or velocity hooks."""
        if abs(source[0] - landing[0]) + abs(source[2] - landing[2]) == 1:
            return abs(source[1] - landing[1]) == 1
        # A two-cell gap has one intervening column. graph.edge reads
        # launch, clearance through the apex and landing on the selected lane.
        if _is_gap_jump(source, landing):
            return True
        # Ambiguous compound moves retain the full search proof.
        span = _water_crossing_span(source, landing)
        if span is None or graph.parkour_edge(source, landing) is not False:
            return False
        shore = graph._water_shore(source, landing, span)
        return isinstance(shore, _WaterShore) and self.water_entry_fits(shore)

    def resolve_search_goal(self, target, *, track_terrain=False):
        if self.target.pickup is not None:
            return _StandingNearState(
                target, point=self.target.pickup.anchor(), clearance=self.target.pickup.clearance
            )
        if self.target.follow_wake is not None:
            return _FollowNearState(target, point=self.actor._navigation_entity_feet(target, self.target.instances))
        return self.actor._navigation_goal(
            self.world.blocks,
            target,
            self.target.instances,
            visibility_budget=self.visibility_budget,
            track_terrain=track_terrain,
        )

    def edit_observations(self, current_goal, resources, *, owns_sneak=False):
        targets = current_goal.moving_points()
        boost = self.actor._navigation_ascent_boost(self.world.blocks)
        capabilities = route_capabilities(self.actor, self.world, owns_sneak=owns_sneak)
        return targets, resources.stamp, capabilities, self.actor._navigation_ascent_start(boost)

    def edit_proof_current(self, proof, current_goal, resources, *, owns_sneak=False):
        if proof is None:
            return False
        reads, observations, placements = proof
        return (reads.current
                and observations == self.edit_observations(current_goal, resources, owns_sneak=owns_sneak)
                and placements.current())

    def same_search_matches(
        self, before, after, window, cell, start_eye, *, edge_pose, across_windows=False, editable=False
    ):
        if before.moving_points() == after.moving_points():
            return True
        if self.target.pickup is not None:
            return False
        x, _, z = window.origin
        radius = window.rules.search_radius
        bounds = (
            None if across_windows else (x - radius, x + radius),
            (window._min_y, window._max_y),
            None if across_windows else (z - radius, z + radius),
        )
        end = perf_counter_ns() + self.slice_ns
        actual_feet = window._goal_feet(cell, start_eye, edge_pose=edge_pose) if start_eye is not None else None
        tread_height = None
        if window._fractional_feet:
            # An unconfirmed edit or opening can change the available heights under the same cell.
            tread_height = (
                (lambda _: None)
                if editable or window.rules.allow_open_doors or window.rules.open_passages
                else window._observed_goal_tread_height
            )
        return before.same_moving_matches(
            after,
            bounds,
            lambda: perf_counter_ns() >= end or self.budget.expired(),
            start_feet=(cell, actual_feet) if actual_feet is not None else None,
            tread_height=tread_height,
        )

    @staticmethod
    def window_prefix(plan, handoffs, current, start_eye):
        """Return only the authorized prefix and any pending interaction origin."""
        expected_eye = None
        if handoffs and handoffs[0].before_edit:
            # The proven suffix authorizes movement only to the next window center.
            waypoint = handoffs[0]
            nodes = plan.nodes[: -waypoint.remaining_nodes]
            plan = replace(
                plan,
                status="partial",
                nodes=nodes,
                cost=waypoint.prefix_cost,
                matches=(),
                edits=(),
                passages=tuple(action for action in plan.passages if action.position in nodes),
            )
        elif handoffs and plan.edits:
            stance = plan.edits[0].stance
            x, y, z = stance
            expected_eye = start_eye if stance == current and start_eye is not None else (x + 0.5, y + 1.62, z + 0.5)
        return plan, expected_eye

    @staticmethod
    def dry_probe_limit(graph, current, goal, remaining):
        """Give a nearby, observed destination room for a cross-window detour."""
        radius = graph.rules.search_radius
        # Two window footprints cover a first sweep and an overlapping
        # origin. Reserve the rest for the normal search and later windows.
        extended = min(2 * (2 * radius + 1) ** 2, remaining // 8)
        if extended > 128:
            bounds = _GoalBounds.resolve(graph, goal)._horizontal_extent()
            if bounds is not None:
                x, _, z = graph.origin
                left, right, near, far = bounds
                # Project the center onto this window. A bounding square
                # corner by itself need not belong to a circular goal.
                a = min(x + radius, max(x - radius, (left + right) // 2))
                b = min(z + radius, max(z - radius, (near + far) // 2))
                levels = goal.cell_heights()
                if levels is not None and levels[0] == levels[1]:
                    heights = [levels[0]]
                else:
                    # The observed surface can be above a tunnel. Check
                    # nearby heights first and bound reads to one subchunk
                    # in either direction even for very large windows.
                    y = current[1]
                    heights = [y]
                    for dy in range(1, min(radius, 16) + 1):
                        heights.extend((y + dy, y - dy))
                for height in heights:
                    cell = a, height, b
                    if (graph.in_bounds(cell) and goal.matches_cell(cell)
                            and graph.blocks.terrain.flat_stance(cell, allow_vegetation=True) is True):
                        return extended
        return min(128, remaining // 2)

    def blocked_plateau(self, graph, start, goal, launch, should_pause):
        """A new horizontal window cannot raise the original height limit."""
        high, low = graph._max_y, graph._min_y
        if (start != graph.origin or start[1] != high or launch.entry_edge is not None
                or not isinstance(goal, NearXZGoal)):
            return
        x, z = goal.position
        radius = int(goal.radius)
        # Limit the optional scan to one subchunk's worth of feet cells.
        # A larger goal or an unseen edge keeps the ordinary recovery.
        if (max(abs(start[0] - x), abs(start[2] - z)) + radius > graph.rules.search_radius
                or (2 * radius + 1) ** 2 * (high - low + 1) > 16 ** 3
                or graph.blocks.terrain.flat_stance(start, allow_vegetation=True) is not True):
            return
        for a in range(x - radius, x + radius + 1):
            for b in range(z - radius, z + radius + 1):
                if not goal._contains_column((a, b)):
                    continue
                if graph.blocks.terrain.flat_stance((a, high + 1, b), allow_vegetation=True) is not True:
                    return
                # The surface alone does not exclude an underground route.
                # Even one missing layer leaves the normal probes and requests intact.
                for y in range(high, low - 1, -1):
                    if should_pause is not None and should_pause():
                        yield
                    if graph.blocks._dry_full_support((a, y, b)) is not True:
                        return
        status = "budget" if self.budget.expired() else "range_limited"
        return NavigationPlan(goal, graph.rules, graph.blocks.dimension_id, start, status)

    def side_exit(self, start, graph, goal, origins, launch, should_pause, endpoint=None, *, unresolved=False):
        """Try a verified turn after a sideways exit or an unresolved ice start."""
        previous = self.world.previous_origin if origins is self.world.window_origins else self.world.graph.origin
        if start != graph.origin or not isinstance(goal.goal, NearXZGoal):
            return
        if previous is None and not (unresolved and self.budget.remaining > 0 and graph.blocks.terrain.ice_stance(start)):
            return
        # A regular forward exit already has the better local proof. Probe
        # on an unknown exit or a return to the preceding window's axis.
        x, _, z = start
        px, _, pz = previous or start
        ex, _, ez = endpoint or start
        radius = graph.rules.search_radius
        if endpoint and not ((abs(x - px) == radius and ex == px and ez == z)
                or (abs(z - pz) == radius and ez == pz and ex == x)):
            return
        base = self.budget.expanded
        limit = self.world.rules.max_expansions - base
        if limit < 8 or self.budget.expired():
            return
        search = StandingSearch(graph, graph.origin, goal, launch, _NO_EDIT_RESOURCES,
                                SearchWindow(window_origins=origins), limit, self.budget.expired, should_pause)
        if search.admit() is not None or search.select_passes() is not None:
            return
        try:
            with closing(probe_side_detour(search, previous)) as steps:
                while True:
                    try:
                        self.budget.expanded = base + next(steps)
                    except StopIteration as done:
                        return done.value
                    yield
        finally:
            self.budget.expanded = base + search.expanded

    @staticmethod
    def steep_descent(graph, plan):
        """A horizontal exit can miss a switchback above an observed valley."""
        rules, goal = graph.rules, plan.goal
        if (not rules.prefer_feasible_ordinary or plan.start != graph.origin
                or not isinstance(goal, NearXZGoal) or not graph.allow_vertical
                or rules.allow_open_doors or rules.open_passages or rules.pressure_passages):
            return False
        x, y, z = plan.start
        gx, gz = goal.position
        distance = abs(x - gx) + abs(z - gz)
        # If descending one block per direct step cannot reach the observed
        # floor, try to prove a longer descent. Check at most 48 support cells
        # of one column. This hint never constrains a match at another height.
        depth = min(y - graph._min_y, 47)
        if distance < depth:
            for drop in range(depth + 1):
                if graph.blocks.air((gx, y - drop - 1, gz)) is not True:
                    return (drop > distance and graph.blocks.terrain.flat_stance(
                        (gx, y - drop, gz), allow_vegetation=True) is True)
        return False

    def search_window(self, graph, current, goal, launch, resources, window, should_pause, fallback=None):
        """Give a dry axial proposal part of the same search budget before full expansion."""
        def solve(options, limit):
            steps = graph._plan_steps(current, goal, limit=limit, expired=self.budget.expired,
                                      should_pause=should_pause, launch=launch, resources=resources, window=options)
            return self.budget.track_search(steps)

        rules = self.world.rules
        left = rules.max_expansions - self.budget.expanded
        # Reserve a full sweep on top of three quarters of the remaining
        # expansions. Tight budgets keep compound moves in the first search.
        sweep = 2 * (2 * rules.search_radius + 1) ** 2
        credit = min(sweep, left // 4 - sweep)
        if window.skip_jump_chains:
            left = self.dry_probe_limit(graph, current, goal, left) if window.detour else min(384, left // 2)
        elif (window.detour and window.detour_progress is not None and credit > 0
              and not (window.preferred_handoffs or graph.allow_parkour or resources.editable)
              and rules.max_digs == rules.max_placements == 0 and launch.defer_walk_edge is None
              and launch.entry_edge is None and not rules._ordinary_steps_only
              and isinstance(goal.goal, NearXZGoal)):
            # Only a complete path may contribute exits. Failure in this
            # restricted movement set says nothing about the full graph.
            exits = []
            route = yield from solve(replace(window, handoffs=exits, axial_probe=True), credit)
            if route.status == "found":
                window.handoffs.extend(exits)
                return route
            left = rules.max_expansions - self.budget.expanded
        if fallback is not None:
            return fallback
        return (yield from solve(window, left))

    def search_steps(
        self, current, current_goal, start_eye, planning_graph, resources, launch, history,
        *, origins=None, ignore_permissions=False, resume=(), accept_terrain=None, should_pause=None,
    ):
        before = self.budget.expanded
        used_deferrals = []
        refused_plan, refusals = None, ()
        can_edit = resources.editable
        preferred = tuple(handoff.stance for handoff in resume) if self.budget.remaining > 0 else ()
        follow_partial = [] if self.target.follow_wake is not None and self.target.pickup is None and not ignore_permissions else None
        clipped_unknown = None
        offer = accept_terrain
        rules = self.plan_rules
        # Keep the local fallback with its own proof and terrain offers.
        if (rules.prefer_feasible_ordinary and rules.max_digs == rules.max_placements == 0
                and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages
                         or ignore_permissions or can_edit or resume)
                and history.deferred_walk is None and _matches_by_cell(current_goal.goal)
                and origins is not None and origins is self.world.window_origins):
            clipped_unknown = []
            offered = []
            if accept_terrain is not None:
                def offer(frontier):
                    accepted = accept_terrain(frontier)
                    offered.append((accepted, frontier))
                    return accepted

        def plan_from_current(*, handoffs=None, preferred_handoffs=(), allow_edits=True,
                              require_edit=True, detour=False, probe=False, fallback=None):
            nonlocal refused_plan, refusals
            skipped_water = False
            # Limit only the dry proof. Keep collision geometry and all live
            # execution permissions, but do not propose opening a passage.
            graph = planning_graph
            if detour:
                graph = graph._with_origin(graph.origin)
                graph.allow_water = False
                graph.rules = replace(graph.rules, allow_open_doors=False, open_passages=())

            def filter_water(shore):
                nonlocal skipped_water
                fits = self.water_entry_fits(shore)
                skipped_water |= not fits
                return fits

            def probe_deferral(search_graph, source, destination):
                record = history.deferred_walk(search_graph, (source, destination))
                if record is None:
                    return False
                if not any(record is saved for saved in used_deferrals):
                    used_deferrals.append(record)
                return True

            def run_plan(out_handoffs, *, defer=True):
                used_deferrals.clear()
                return self.search_window(
                    graph, current, current_goal, should_pause=should_pause, fallback=fallback,
                    launch=(replace(launch, defer_walk_edge=probe_deferral)
                            if defer and history.deferred_walk is not None else launch),
                    resources=resources if allow_edits else _NO_EDIT_RESOURCES,
                    window=SearchWindow(
                        window_origins=origins,
                        missed_exit=self.world.missed_exit if origins is self.world.window_origins else None,
                        handoffs=out_handoffs,
                        preferred_handoffs=preferred_handoffs,
                        require_edit=require_edit,
                        detour=detour,
                        skip_jump_chains=probe,
                        detour_progress=(history.detour if rules.prefer_feasible_ordinary and detour
                                         and not (allow_edits or probe and history.probe_detour) else None),
                        clipped_unknown=clipped_unknown if out_handoffs is None and not probe else None,
                        accept_terrain=offer if out_handoffs is None and not probe else None,
                        section_coverage=self._section_coverage if clipped_unknown is not None else None,
                        follow_partial=follow_partial if out_handoffs is None else None,
                    ),
                )

            previous_filter = graph._water_entry_filter
            graph._water_entry_filter = filter_water if graph.allow_water else None
            try:
                plan = yield from run_plan(handoffs)
                if (
                    used_deferrals
                    and plan.status in ("unknown", "unreachable", "range_limited")
                    and not self.budget.expired()
                    and self.budget.expanded < self.world.rules.max_expansions
                ):
                    # A live launch refusal already tested this departure. A
                    # second unrestricted search would offer the same input.
                    # Keep the filtered unknown, including any terrain request.
                    if (plan.status == "unknown" and not can_edit and not skipped_water
                            and all(not record.unreported and record.edge[0] == current
                                    and history.deferred_walk(graph, record.edge) is record
                                    for record in used_deferrals)):
                        refused_plan, refusals = plan, tuple(used_deferrals)
                        return plan
                    # Provisional footing still gets its unfiltered retry.
                    if handoffs is not None:
                        handoffs.clear()
                    plan = yield from run_plan(handoffs, defer=False)
            finally:
                graph._water_entry_filter = previous_filter
            if skipped_water and plan.status not in ("found", "partial", "budget"):
                # Prove that the missing route was a budget issue using the
                # same expansion and time allowance as the filtered search.
                available = yield from run_plan(None if handoffs is None else [])
                if available.status == "found":
                    return replace(available, status="budget", nodes=(), matches=(), cost=None, edits=(), passages=())
                if available.status in ("budget", "unknown"):
                    return available
            return plan

        handoffs = []
        plan = None
        probe = history.probe_detour and not preferred and not can_edit and origins is self.world.window_origins
        allow_side = origins and not (resume or can_edit or ignore_permissions or history.deferred_walk
                                      or self.target.pickup or self.target.follow_wake)
        if probe and allow_side:
            limit = yield from self.blocked_plateau(planning_graph, current, current_goal.goal, launch, should_pause)
            if limit is not None:
                return self.select_exit(limit, planning_graph, handoffs, start_eye, before,
                                        used_deferrals, follow_partial, (), None)
            # The first search already stalled. Try the bounded turn before
            # paying for a second full search on the same terrain.
            side = yield from self.side_exit(current, planning_graph, current_goal, origins, launch, should_pause)
            if side is not None:
                return self.select_exit(None, planning_graph, handoffs, start_eye,
                                        before, used_deferrals, follow_partial, (), side)
        if probe and planning_graph._parkour_chains is not None:
            # Cheap straights, steps and swims can settle before another
            # expensive round of multi-jump trajectory simulations.
            plan = yield from plan_from_current(allow_edits=False, probe=True)
        if preferred or probe and (plan is None or plan.status not in ("partial", "found")):
            # A dry detour may backtrack only with a complete proof. A local
            # probe limit does not exhaust the enclosing action.
            plan = yield from plan_from_current(
                handoffs=handoffs, preferred_handoffs=preferred, allow_edits=False, require_edit=False,
                detour=probe or bool(resume and resume[0].detour), probe=probe,
            )
            if probe and plan.status != "found":
                plan = None
                handoffs.clear()
        if (
            self.edits.confirmed_window_edit
            and can_edit
            and not ignore_permissions
            and self.budget.remaining > 0
            and (plan is None or plan.status not in ("found", "budget"))
        ):
            # Another observed exit may reach the goal without another edit.
            plan = yield from plan_from_current(handoffs=handoffs, allow_edits=False, require_edit=False)
        if plan is None or plan.status not in ("found", "partial", "budget"):
            plan = yield from plan_from_current()
        if preferred and can_edit and plan.status not in ("found", "budget"):
            proof = yield from plan_from_current(handoffs=handoffs, preferred_handoffs=preferred, require_edit=False)
            if proof.status in ("found", "budget"):
                plan = proof
        if (
            self.world.window_origins is not None
            and self.budget.remaining > 0
            and can_edit
            and plan.status not in ("found", "partial", "budget")
        ):
            proof = yield from plan_from_current(handoffs=handoffs)
            if proof.status in ("found", "budget", "unknown"):
                plan = proof
        # Only a confirmed exit in this exact failed pass can justify
        # a probe. Preserve accepted requests and announcement waits.
        clipped, turn = clipped_unknown[-1] if clipped_unknown else (None, None)
        uncertain = plan is clipped and not any(
            accepted or self.terrain_coverage(frontier, start_confirmed=True)[1] for accepted, frontier in offered)
        if (
            (plan.status == "range_limited" or uncertain and not history.probe_detour)
            and self.world.window_origins is not None and origins is self.world.window_origins
            and not ignore_permissions and self.budget.remaining > 0
            and self.budget.expanded < self.world.rules.max_expansions
            and not self.budget.expired()
            and _matches_by_cell(current_goal.goal) and not self.world.rules.pressure_passages
        ):
            # Preserve an intact detour before exploring terrain changes.
            # A mixed route must also reach the goal in the projected world
            # before we can walk away from it. Both passes share one budget.
            proof = yield from plan_from_current(handoffs=handoffs, allow_edits=False, require_edit=False,
                                                 detour=True, probe=uncertain)
            if can_edit and proof.status not in ("found", "budget"):
                proof = yield from plan_from_current(handoffs=handoffs, require_edit=False, detour=True)
            if proof.status in ("found", "partial") or proof.status == "budget" and (not uncertain or self.budget.expired()):
                plan = proof
        if uncertain and plan is clipped and turn is not None:
            plan = turn
        side = None
        if (allow_side and not probe and plan.status in ("partial", "unknown")
                and not (handoffs or plan.passages or plan.edits or plan.water_turns)):
            side = yield from self.side_exit(plan.start, planning_graph, current_goal, origins, launch,
                                             should_pause, plan.endpoint, unresolved=uncertain and plan is clipped)
            if side is None and plan.status == "partial" and self.steep_descent(planning_graph, plan):
                plan = yield from plan_from_current(handoffs=handoffs, allow_edits=False, require_edit=False,
                                                    detour=True, fallback=plan)
        return self.select_exit(plan, planning_graph, handoffs, start_eye, before, used_deferrals,
                                follow_partial, refusals if plan is refused_plan else (), side)

    def select_exit(self, plan, planning_graph, handoffs, start_eye, before, used_deferrals,
                    follow_partial, rejected, side):
        """Keep the original path and its evidence unless a verified exit replaces it."""
        if side is not None:
            plan = side.plan
            handoffs.extend(side.handoffs)
        full_detour = (plan if side or (handoffs and handoffs[0].detour and plan.status == "found"
                       and handoffs[0].before_edit and not plan.passages and _matches_by_cell(plan.goal)) else None)
        plan, expected_eye = self.window_prefix(plan, handoffs, plan.start, start_eye)
        # Publish the call's permissions, including other dimensions. Searches
        # account for spent edits separately, for the lifetime of this action.
        plan = replace(plan, rules=self.plan_rules, expanded=self.budget.expanded - before)
        descent_certificate = self.descent_certificate(plan, planning_graph, used_deferrals)
        approach = (
            replace(follow_partial[0], rules=self.plan_rules, expanded=plan.expanded)
            if follow_partial and plan.status in ("unknown", "unreachable", "range_limited")
            else None
        )
        candidate = RouteCandidate(plan, expected_eye=expected_eye, handoffs=tuple(handoffs),
                                   activation_reads=side.reads if side else None,
                                   descent_certificate=descent_certificate, refused_launches=rejected)
        return candidate, approach, full_detour

    def descent_certificate(self, plan, graph, used_deferrals):
        # Failed launches can influence routing, never authorize a direct stop.
        if (used_deferrals and all(record.handoff_eligible for record in used_deferrals)
                and self.target.pickup is None and plan.status == "found" and not (plan.edits or plan.passages)):
            for source, destination in pairwise(plan.nodes):
                if (source[1] - destination[1] == 1
                        and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) == 1
                        and graph.edge(source, destination, allow_ordinary=False) is True):
                    return (source, destination), tuple(used_deferrals)
        return None

    def live_steps(
        self, current, current_goal, start_eye, bounds, resources, *, history, staged_window=None,
        entry_edge=None, offset_tread=False, forecast=None, **options
    ):
        """Yield cooperative checkpoints without performing movement or installing a graph."""
        if forecast is not None and (staged_window is None or not current_goal.can_forecast(self.world.graph)
                                     or start_eye is not None or entry_edge is not None or offset_tread
                                     or resources is not _NO_EDIT_RESOURCES or self.target.pickup is not None
                                     or self.target.follow_wake is not None):
            raise ValueError("a window forecast requires a fixed walk or distant click without edits")
        if staged_window is None:
            # All replans use current abilities and keep the original vertical bounds.
            planning_graph = self.actor._navigation_graph(
                self.world.blocks, self.world.start, bounds, pickup=self.target.pickup
            )
            planning_graph.origin = self.world.graph.origin
            origins = self.world.window_origins
        else:
            planning_graph = staged_window
            origins = self.world.window_origins | {planning_graph.origin}
        planning_graph.shared_passages = self.world.graph.shared_passages
        track_edits = self.edit_resources is not None and forecast is None
        terrain_reads = self.world.blocks.terrain_proof()
        ignore_permissions = options.get("ignore_permissions", False)
        with self.world.blocks._track_navigation_terrain(terrain_reads):
            current_goal = self.resolve_search_goal(
                current_goal.goal, track_terrain=options.get("accept_terrain") is not None
            )
            observations = self.edit_observations(current_goal, resources) if track_edits else None

        # A forecast can prove a selected walk from its future stance.
        # The actual crossing and departure still need live admission.
        initial = (terrain_reads.fork_reads() if (staged_window is None or forecast is not None)
                   and entry_edge is None
                   and not offset_tread and current_goal.fixed_walk_goal()
                   and (not track_edits or _matches_by_cell(current_goal.goal))
                   and self.target.pickup is None and self.target.follow_wake is None else None)

        def pose_stamp():
            if forecast is not None:
                return forecast()
            return self.actor._planning_pose(
                self.world.blocks, self.world.rules, owned=True,
                visibility=self.visibility_standing())

        def finish(answer, latest_goal):
            candidate, approach, full_detour = answer
            plan = candidate.plan
            # Each changed sample already passed same_search_matches. Only a
            # complete negative search has no approach or frontier to redirect.
            equivalent_window = (
                planning_graph if isinstance(latest_goal, _FollowNearState)
                and plan.status == "unreachable" and approach is None and not editable
                and not across_windows else None
            )
            if (
                latest_goal.moving_points() != points
                and self.target.follow_wake is not None
                and plan.status != "found" and equivalent_window is None
            ):
                return None
            if latest_goal.moving_points() != points and plan.status == "partial":
                distance = planning_graph._window_metric(latest_goal)
                if distance is None or distance(plan.endpoint) >= distance(planning_graph.origin):
                    return None
            graph = planning_graph if staged_window is None else None
            follow = (
                _FollowSearchEvidence(plan, latest_goal, terrain_reads, approach, search_position, equivalent_window)
                if graph is not None and self.target.follow_wake is not None and not ignore_permissions
                else None
            )
            proof = (terrain_reads, observations, launch.placements) if track_edits else None
            detour = None
            if full_detour is not None:
                detour = DetourPath(replace(full_detour, rules=self.plan_rules),
                                    candidate.activation_reads or terrain_reads,
                                    window_capabilities(self.actor, self.world),
                                    (resources.stamp, launch.placements) if full_detour.edits else None)
            activation = terrain_reads if staged_window is not None or (detour and detour.edit_proof) else candidate.activation_reads
            if not self.target.instances and (plan.status == "found" or (
                    plan.status == "partial" and (forecast is not None or not track_edits))):
                if initial is not None and not (plan.passages or candidate.handoffs or full_detour
                                                or candidate.descent_certificate or candidate.expected_eye is not None):
                    if not plan.edits:
                        activation = selected_walk_reads(
                            planning_graph, latest_goal, plan, initial, terrain_reads, self.budget.expired,
                            forecast_step=self.forecast_step if forecast is not None else None,
                        ) or terrain_reads
                    elif (plan.rules.edit_policy == "cost" and proof and not ignore_permissions
                          and terrain_reads.current and not planning_graph.shared_passages
                          and self.target.preferred_goal is None):
                        # Rank alternatives once. Retain only dependencies of the
                        # selected itinerary if it reproduces the original price.
                        with self.world.blocks._track_navigation_terrain(initial):
                            price = self.fixed_route_cost(planning_graph, latest_goal,
                                                          launch, available, plan.nodes, plan.edits)
                        if price is not None and price == plan.cost and initial.current:
                            activation = initial
                            proof = (initial, observations, launch.placements)
                if activation is None and plan.rules._ordinary_steps_only:
                    activation = terrain_reads
            return replace(candidate, stamp=proof, graph=graph, follow=follow, detour=detour,
                           verified_points=latest_goal.moving_points(), activation_reads=activation)

        pose = pose_stamp()
        if pose is None:
            return None
        search_position = self.actor.input_position
        points = current_goal.moving_points()
        latest_goal = current_goal
        available = resources if ignore_permissions else resources.permitted()
        editable = available.editable
        if forecast is not None:
            # No current velocity or live contact hooks at a hypothetical stance.
            launch = SearchLaunch(placements=PlacementProbe(lambda: self.actor._navigation_placement_boxes(self.world.blocks)),
                                  used_ascents=history.used_ascents)
        else:
            launch = self.actor._search_launch(
                planning_graph, start_eye=start_eye, entry_edge=entry_edge,
                offset_tread=offset_tread, used_ascents=history.used_ascents, read_only=False,
                ordinary_start=(self.world.ordinary_departure if self.actor._foot_cell(search_position) == current else None),
                visibility=self.visibility_standing,
            )
        across_windows = self.world.window_origins is not None and (editable or (options.get("resume") and self.budget.remaining > 0))
        slice_end = perf_counter_ns() + self.slice_ns
        steps = self.search_steps(
            current,
            current_goal,
            start_eye,
            planning_graph,
            available,
            launch,
            history,
            origins=origins,
            should_pause=lambda: perf_counter_ns() >= slice_end,
            **options,
        )
        with closing(steps):
            while True:
                try:
                    with (
                        self.world.blocks._track_navigation_terrain(terrain_reads),
                        self.world.blocks._cache_navigation_blocks(),
                    ):
                        next(steps)
                except StopIteration as done:
                    return finish(done.value,latest_goal)
                yield
                # The action can yield or release input at this boundary. Its
                # observed result must be re-read before continuing the search.
                if not terrain_reads.current or pose_stamp() != pose:
                    return None
                if points:
                    updated_goal = self.resolve_search_goal(current_goal.goal)
                    if updated_goal.moving_points() != latest_goal.moving_points():
                        with self.world.blocks._track_navigation_terrain(terrain_reads):
                            if not self.same_search_matches(
                                current_goal,
                                updated_goal,
                                planning_graph,
                                current,
                                start_eye,
                                edge_pose=launch.entry_edge is not None,
                                across_windows=across_windows,
                                editable=editable,
                            ):
                                return None
                    latest_goal = updated_goal
                if (
                    track_edits
                    and self.edit_observations(latest_goal, self.edit_resources(bounds, None))[1:] != observations[1:]
                ):
                    return None
                if not launch.placements.current():
                    return None
                slice_end = perf_counter_ns() + self.slice_ns

    def terrain_coverage(self, frontier, *, start_confirmed):
        announced, approach = self._section_coverage(
            frontier.nodes[-1], frontier.sections, supported=start_confirmed or len(frontier.nodes) > 1)
        return announced, approach and not frontier.observation_only

    def _section_coverage(self, cell, sections, *, supported=True):
        """Check request and approach eligibility without offering or reserving a route."""
        fx, fy, fz = (axis >> 4 for axis in cell)
        announced = any(
            self.world.blocks._requestable_column(tuple(axis << 4 for axis in section)) is not None
            for section in sections
        )
        # An observed section may be air even when the starting footprint still lacks known support.
        approach = (
            supported
            and self.world.blocks._section_observed((fx, fy, fz))
            and any(
                (sx, sz) != (fx, fz) and not self.world.blocks.column_coverage((sx, sz)).announced
                for sx, _, sz in sections
            )
        )
        return announced, approach

    def fixed_route_cost(self, graph, goal, launch, resources, nodes, edits):
        """Replay only the chosen edges and ordered edits in the caller's terrain proof."""
        search = StandingSearch(graph, nodes[0], goal, launch, resources,
                                SearchWindow(), None, self.budget.expired, None)
        with graph.blocks._cache_navigation_blocks():
            return search.recheck_route(nodes, edits)

    def route_after_edit(self, plan, current, goal, bounds, start_eye, used_ascents, resources):
        """Use the old nodes only as geometry. Rebuild every remaining edit from live observations."""
        world = self.world
        if (plan.dimension_id != world.dimension or not plan._permits_edit_replay(goal.goal)
                or self.target.pickup is not None or self.target.follow_wake is not None
                or self.target.preferred_goal is not None or self.target.instances
                or world.graph.shared_passages or self.budget.expired()):
            return None
        edit, remaining = plan.edits[0], plan.edits[1:]
        if remaining and self.edit_resources is None:
            return None
        if current != (edit._tower_landing or edit.stance) or plan.nodes.count(current) != 1:
            return None
        nodes = plan.nodes[plan.nodes.index(current):]
        if len(nodes) < 2:
            return None
        suffix = replace(plan, start=current, nodes=nodes, edits=remaining, expanded=0)
        return self.replay_route(suffix, goal, bounds, start_eye, used_ascents, resources, after_edit=True)

    def replay_route(self, plan, goal, bounds, start_eye, used_ascents, resources, *, after_edit=False):
        """Reprice a prepared route or the remaining suffix after an edit or correction."""
        world = self.world
        current, nodes, remaining = plan.start, plan.nodes, plan.edits
        reads = world.blocks.terrain_proof()
        with world.blocks._track_navigation_terrain(reads):
            # Reprice the fixed suffix under the same moves as the original
            # edit pass. A new search still gets all current capabilities.
            graph = self.actor._navigation_graph(world.blocks, world.start, bounds)
            if after_edit:
                graph = graph._for_edit_pass()
            graph.origin = world.graph.origin
            if not graph.in_bounds(current):
                return None
            launch = self.actor._search_launch(
                graph, start_eye=start_eye, entry_edge=None, offset_tread=False, read_only=False,
                ordinary_start=world.ordinary_departure, used_ascents=used_ascents,
                visibility=self.visibility_standing)
            observations = self.edit_observations(goal, resources) if remaining else None
            cost = self.fixed_route_cost(graph, goal, launch, resources.permitted(), nodes, remaining)
        if cost is None or not reads.current or not launch.placements.current():
            return None
        route = replace(plan, reused=True, cost=cost)
        stamp = (reads, observations, launch.placements) if remaining else None
        return RouteCandidate(route, stamp=stamp, graph=graph, activation_reads=reads)

    def prepared_route(self, candidate, current, goal, start_eye, bounds, resources, *, entry_edge, offset_tread):
        """Recheck the one proposal already claimed by the new action."""
        actor, world = self.actor, self.world
        plan, evidence = candidate.plan, candidate._proof

        def unavailable():
            expired = self.budget.expired()
            failed = replace(plan, goal=goal.goal, status="budget" if expired else "unknown",
                             nodes=(), matches=(), edits=())
            return RouteCandidate(failed, failure_reason=None if expired else "prepared_route_invalid")

        if (self.world.window_origins is None or bool(plan.edits) != (self.edit_resources is not None)
                or self.target.pickup is not None or self.target.follow_wake is not None
                or self.target.preferred_goal is not None or self.target.instances
                or self.edits.resume_handoffs
                or plan.start != current or world.graph.origin != current or plan.nodes[0] != current
                or bounds != world.rules or plan.expanded > self.plan_rules.max_expansions
                or replace(plan.rules, max_expansions=self.plan_rules.max_expansions) != self.plan_rules
                or not candidate.plan._accepts_goal(goal.goal)
                or evidence.contact_entry != (entry_edge is not None) or evidence.offset_tread != offset_tread
                or evidence.invalidated_by(actor, world.blocks, world.rules, phase="active", plan=plan) is not None
                or (entry_edge is not None and entry_edge(plan.nodes[1] if len(plan.nodes)>1 else current) is not True)):
            return unavailable()
        if plan.edits:
            selected = replace(plan, goal=goal.goal, rules=self.plan_rules)
            replay = self.replay_route(selected, goal, bounds, start_eye, frozenset(), resources)
            return replay if replay is not None else unavailable()
        matched, faces = world.graph.check_goal(
            goal, plan.endpoint, eye=start_eye if plan.endpoint == current else None,
            visibility_standing=self.visibility_standing if plan.endpoint == current else None)
        if matched is not True or self.budget.expired():
            return unavailable()
        # The attempt already charged every candidate, including this one.
        adopted = replace(plan, goal=goal.goal, rules=self.plan_rules, matches=faces, reused=True)
        return RouteCandidate(adopted, activation_reads=evidence.terrain)
