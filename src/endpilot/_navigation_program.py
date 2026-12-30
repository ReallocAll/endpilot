"""Incremental proof compiler. Each yield requires an actual reply or completed leg."""

import asyncio
from dataclasses import dataclass
from time import perf_counter_ns

from ._navigation_axial import AxialPlan
from ._navigation_terrain import (
    UnprovedSand, has_registered_halo_candidate, prove_sand_backing, TerrainFit, RegisteredHalo,
    fit_roles, fit_standing, standing_box,
)
from ._navigation_corridor import OpenPassageRiseRoute
from ._navigation_dry_action import NeedSupplementalRead
from ._navigation_dry_sequence import DryWaypointPlan
from ._navigation_dynamic import CutChoice, CutFooting, select_cut
from ._navigation_frontier import (
    InitialFrontier, _route_phases, _with_plan_failure, finish_frontier, finish_near_frontier,
    propose_frontier,
)
from ._navigation_motion import DryFrame, NoDryMotion, _MAX_PROGRAM_FRAMES
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from ._navigation_predicted_place import level_placement_origin
from ._navigation_dry_terrain import DryTerrain
from .client_clock import TICK_PERIOD_NS
from .navigation import NearXZGoal, XZGoal


@dataclass(frozen=True, slots=True)
class Leg:
    frames: tuple[DryFrame, ...]
    settle: bool = False


class DryProgram:
    """One budget and one prefix of definitely submitted input for every plan."""

    def __init__(self, opening, terrain: DryTerrain, current):
        self.opening = opening
        self.terrain = terrain
        self.protocol = terrain.protocol
        self.current = current
        self.budget = DryWorkBudget()
        self.sent = 0
        self.moving = 0
        self.attempted = self.attempted_motion = False
        self.uncertain: DryFrame | None = None
        self.terminal = None
        self.history = ()
        self.waypoints = []
        self.deadline = None
        self.next_input_ns = 0

    @property
    def available_ns(self):
        return int((self.deadline - asyncio.get_running_loop().time()) * 1_000_000_000)

    @property
    def remaining(self):
        return self.limit - self.charged

    @property
    def charged(self):
        # A failed handoff ends the program. No later leg can pay its debt.
        return self.sent + int(self.uncertain is not None)

    @property
    def release_unconfirmed(self):
        return self.uncertain is not None or (self.terminal is not None and not self.terminal.neutral)

    def attempting(self, frame):
        self.attempted = True
        self.attempted_motion |= not frame.neutral

    def interrupted(self, frame, receipt):
        if receipt.tick is not None:
            self.uncertain = frame

    def confirmed(self, frame):
        self.sent += 1
        self.moving += int(not frame.neutral)
        self.terminal = frame

    def compile(self, plan, goal, ticks):
        self.limit = ticks
        if isinstance(plan, DryWaypointPlan):
            return self._waypoints(plan)
        if isinstance(plan, InitialFrontier):
            return self._dynamic(plan, goal)
        if isinstance(plan, AxialPlan):
            return self._axial(plan, goal)
        return self._local(plan)

    def _promote_stage(self, plan, index, route, rows):
        stage = plan.stages[index]
        needed = plan.stage_dependencies(index, route)
        self._promote_owners(needed, rows)
        cut = self.terrain.current
        if cut.query is not stage.query or not cut.received():
            return
        body = {(x, y+dy, z) for x, y, z in route.cells for dy in (0, 1)}
        if index + 1 < len(plan.stages):
            body.update(plan._frontier_roles(index).body)
        self.terrain.remember_floor(rows, needed | stage.required_owners, body)

    def _remember_route_floor(self, stage, reply, route, needed):
        cut = self.terrain.current
        if (cut.query is not stage.query or not cut.received(reply) or not self.current()):
            return
        try:
            rows = stage.query.decode(self.protocol, reply)
        except (TypeError, ValueError):
            return  # a valid plan may not have needed every optional row
        if type(route) is OpenPassageRiseRoute:
            # The composed route has shape-specific roles. Only redundant
            # base cells can use the common interchangeable floor proof.
            self.terrain.remember_floor(rows, stage.required_owners - needed, frozenset())
        else:
            phases = tuple(_route_phases(route))
            owners = stage.required_owners.union(*(phase.owners for phase in phases))
            body = frozenset().union(*(phase.body for phase in phases))
            self.terrain.remember_floor(rows, owners, body)

    def _promote_owners(self, needed, rows=None):
        if not self.current():
            raise PermissionError("frontier promotion authority lost")
        self.terrain.promote(needed, rows)

    def _reuse_opening_read(self, query, raw):
        cut = self.terrain.current
        return (self.terrain.count == 1 and cut.query is query
                and cut.received(raw) and self.current() and self.terrain.allows(query)
               )

    def _finish_supplemental(self, plan, first, read, *, max_frames, work_budget):
        scope_reason = read.purpose + "_scope_unavailable"
        time_reason = read.purpose + "_time_budget"
        source = self.terrain.current
        if (self.sent
                or not self._reuse_opening_read(plan.query, first)
                or not self.terrain.allows(read.query)):
            raise NoDryRoute(scope_reason)
        remaining_ns = self.available_ns
        if read.frame_count * TICK_PERIOD_NS > remaining_ns:
            raise NoDryMotion(time_reason)
        first_rows = source.query.decode(self.protocol, first)
        clean = self.terrain.clean(first_rows)
        # Keep the exact observed roles and known prefix of every pending
        # sand chain watched while the lower observation is in flight.
        self._promote_owners(read.known, clean)
        self.terrain.declare(read.query, frozenset(), backing_only=True)
        reply = yield read.query
        route, frames, clean = plan.compile_supplemental(
            self.protocol, first, read, reply, max_frames=max_frames,
            dirty=frozenset(self.terrain.dirty & (plan.query.owners | read.query.owners)),
            work_budget=work_budget)
        # The additional passive receipt and reproof may have consumed
        # time reserved by the first preflight. Do not begin a program
        # that already cannot fit the original full neutral-ended budget.
        remaining_ns = self.available_ns
        if len(frames) * TICK_PERIOD_NS > remaining_ns:
            raise NoDryMotion(time_reason)
        self._promote_owners(read.dependencies(plan, route), clean)
        return route, frames

    def _local(self, plan):
        stage = plan.opening
        remaining = min(_MAX_PROGRAM_FRAMES, self.remaining)
        self.terrain.declare(stage.query, stage.required_owners)
        reply = yield stage.query
        ordinary_nonlevel = False
        try:
            route, frames = plan.compile(
                self.protocol, reply, max_frames=remaining,
                dirty=self.terrain.dirty & plan.query.owners, work_budget=self.budget)
            ordinary_nonlevel = (type(route) is DryRoute and not route.sand_dependencies
                                 and any(cell[1] != route.cells[0][1] for cell in route.cells))
        except NeedSupplementalRead as needed:
            route, frames = yield from self._finish_supplemental(
                plan, reply, needed.read, max_frames=remaining, work_budget=self.budget)
        except NoDryRoute as refused:
            if not self._reuse_opening_read(stage.query, reply):
                raise
            route, frames = plan.compile_remaining(
                self.protocol, reply, refused, max_frames=remaining,
                dirty=self.terrain.dirty, work_budget=self.budget)
            if len(frames) * TICK_PERIOD_NS > self.available_ns:
                raise refused from None
        if not self.terrain.current.backing_only:
            needed = plan.single_dependencies(route)
            if needed:
                self._promote_owners(needed)
            if ordinary_nonlevel or type(route) is OpenPassageRiseRoute:
                self._remember_route_floor(stage, reply, route, needed)
        yield Leg(frames)
        if plan.near_goal is None and type(route) is DryRoute and self.terrain.count == 1:
            # Optional placement proof from the original, still-clean receipt.
            try:
                clean = self.terrain.clean(plan.query.decode(self.protocol, reply))
                return level_placement_origin(route, frames, clean)
            except ValueError:
                pass

    def _waypoints(self, plan):
        self.terrain.declare(plan.query, standing_box(plan.start, plan.start).owners)
        reply = yield plan.query
        rows = self.terrain.clean(plan.query.decode(self.protocol, reply))
        available_ns = self.available_ns
        # One initial clock slot and three extra ticks per neutral handoff.
        available_frames = available_ns // TICK_PERIOD_NS - 1 - 3 * (len(plan.goals) - 1)
        legs = plan.compile(rows, max_frames=min(self.remaining, available_frames), budget=self.budget)
        self._promote_owners(frozenset().union(*(leg.dependencies for leg in legs)), rows)
        for leg in legs:
            yield Leg(leg.frames, settle=True)
            self.waypoints.append(self.terminal.position)

    def _axial(self, plan, goal):
        stages = plan.stages
        rows = {}
        deferred_fringe = []
        work_budget = self.budget

        backing_extra = stages[0].backing_extra

        def clean_rows(*, include_backing=False):
            return self.terrain.clean(rows, () if include_backing else backing_extra)

        def opening_backing(stage):
            # Prove the complete opening, and require actual use of new rows.
            if (not stage.backing_extra or
                    fit_standing(stage.start, stage.start, clean_rows()) is not TerrainFit.UNKNOWN):
                return False
            roles = standing_box(stage.start, stage.start)
            view = clean_rows(include_backing=True)
            try:
                backing = prove_sand_backing(roles, view,
                                            registered=RegisteredHalo.from_owners(stage.query.owners))
            except UnprovedSand:
                return False
            return (bool(backing.dependencies & stage.backing_extra)
                    and fit_roles(roles, view, _sand_backing=backing) is TerrainFit.CLEAR)

        def expand_rows():
            # Same immutable original replies, all allowed owners
            # registered at link entry. Only a failed straight proof
            # pays to materialize their optional fringe.
            while deferred_fringe:
                read, raw = deferred_fringe.pop()
                rows.update(read.query.decode(self.protocol, raw))
            return clean_rows()

        for index, stage in enumerate(stages):
            terminal, forward_history = self.terminal, self.history
            remaining = min(_MAX_PROGRAM_FRAMES, self.remaining)
            if remaining <= 0:
                raise NoDryMotion("input_budget")
            self.terrain.declare(stage.query, stage.required_owners)
            reply = yield stage.query
            if stage.base_owners is not None:
                deferred_fringe.append((stage, reply))
            rows.update(stage.base_query.decode(self.protocol, reply))
            near = plan.near_goal
            finish = plan.compile_near_stage(
                clean_rows(), index, terminal, forward_history, max_frames=remaining,
                work_budget=work_budget, expand_rows=expand_rows) if near is not None else None
            if finish is not None:
                route, frames = finish.route, finish.frames
                if (route.cells[0] != stage.start or not near._contains_column(route.cells[-1][::2])
                        or any(cell[1] != stage.start[1] for cell in route.cells)
                        or not frames or not frames[-1].neutral):
                    raise NoDryRoute("frontier_geometry_unproven")
                # A final regional sweep does not own the next cold
                # frontier, and needs only its actual dependencies.
                self._promote_owners(finish.dependencies, clean_rows())
            else:
                if near is not None and near._contains_column(stage.end[::2]):
                    raise NoDryRoute("frontier_geometry_unproven")
                if index + 1 < len(stages) and not self.terrain.allows(stages[index + 1].query):
                    raise NoDryRoute("frontier_terrain_unavailable")
                try:
                    route, frames = plan.compile_stage(
                        clean_rows(), index, terminal, forward_history, max_frames=remaining,
                        work_budget=work_budget, expand_rows=expand_rows)
                except NoDryMotion as error:
                    _with_plan_failure(error, index, "motion_compile", "candidate_refused")
                    raise
                except NoDryRoute as error:
                    # The actual stage is known here, not a block or role.
                    reason = str(error)
                    if (reason in ("frontier_geometry_unproven", "geometry_unproven") and type(goal) is XZGoal
                            and index == 0 and len(stages) > 1 and stage.fringe_bounds is not None
                            and not self.sent and self.terminal is None
                            and self._reuse_opening_read(stage.query, reply)
                            and self.terrain.registered == stage.query.owners
                            and not self.terrain.dirty & stage.ordinary_owners and work_budget.remaining
                            and rows.keys() >= stage.ordinary_owners
                            and ((reason == "frontier_geometry_unproven"
                                  and fit_standing(stage.end, stage.end, clean_rows()) is TerrainFit.BLOCKED)
                                 or opening_backing(stage))):
                        yield from self._dynamic(stage, goal,
                                                  adopted_rows=clean_rows(include_backing=True),
                                                  backing_extra=backing_extra)
                        return
                    if reason in ("frontier_geometry_unproven", "geometry_unproven"):
                        _with_plan_failure(error, index, "frontier_search", "geometry_unproven")
                    elif reason == "ordinary_plan_unavailable":
                        _with_plan_failure(error, index, "frontier_search", "no_route_in_observed_window")
                    elif reason == "goal_stance_blocked_in_window":
                        _with_plan_failure(error, index, "frontier_search", "stance_blocked")
                    elif reason == "opening_stance_blocked":
                        phase = "opening_stance" if index == 0 else "handoff_stance"
                        _with_plan_failure(error, index, phase, "stance_blocked")
                    raise
                if index + 1 < len(stages) and len(frames) >= self.remaining:
                    raise NoDryMotion("input_budget")
                self._promote_stage(plan, index, route, clean_rows())
            yield Leg(frames)
            if finish is not None:
                return

    def _dynamic(self, opening_cut, goal, *,
                             adopted_rows=None, backing_extra=frozenset()):
        """Use the same original reader and typed input owner for each cut."""
        near = type(goal) is NearXZGoal
        frontier_goal = goal if near else goal.position
        near_finish_extra = getattr(opening_cut, "near_finish_owners", frozenset())
        near_finish_column = getattr(opening_cut, "near_finish_column", None)
        if adopted_rows is None:
            self.terrain.declare(opening_cut.query, opening_cut.required_owners)
            rows = {}
        else:
            rows = adopted_rows
        budget = self.budget
        visited = set()
        start = opening_cut.start
        footing = CutFooting.OTHER
        while self.current():
            terminal, history = self.terminal, self.history
            if adopted_rows is not None:
                # The exact opening receipt and its registered owners already
                # belong to this action. Do not request that signed group again.
                index = self.terrain.count - 1
                query = opening_cut.query
                adopted_rows = None
            else:
                index = self.terrain.count
                query = self.terrain.pending.query
                reply = yield query
                rows.update(query.decode(self.protocol, reply))
            observed = self.terrain.clean(rows)
            all_clean = ({pos: row for pos, row in observed.items() if pos not in near_finish_extra}
                         if near_finish_extra else observed)
            higher = getattr(opening_cut, "higher_owners", frozenset()) if index == 0 else frozenset()
            turn = getattr(opening_cut, "turn_owners", frozenset()) if index == 0 else frozenset()
            if turn:
                # Reserved elbow rows enter the normal view only after the
                # first proved cut and its separate current reply.
                all_clean = {pos: row for pos, row in all_clean.items() if pos not in turn}
            higher_rows = all_clean
            if higher:
                all_clean = {pos: row for pos, row in all_clean.items() if pos not in higher}
            clean = {pos: row for pos, row in all_clean.items() if pos not in backing_extra} if backing_extra else all_clean
            remaining = self.remaining
            remaining_ns = self.available_ns
            # The passive next read and pure planning can overlap settling;
            # reserve any remaining fence time before budgeting movement.
            remaining_ns -= max(0, self.next_input_ns - perf_counter_ns())
            limit = min(_MAX_PROGRAM_FRAMES, remaining, remaining_ns // TICK_PERIOD_NS)
            if limit <= 0:
                raise NoDryMotion("input_budget")
            def finish(*, drop_count=0, sand_registered=None):
                view = all_clean if type(sand_registered) is RegisteredHalo else clean
                try:
                    if near:
                        return finish_near_frontier(view, goal, start, self.opening.ready, self.opening.look,
                                                    terminal=terminal, forward_history=history,
                                                    budget=budget, max_frames=limit,
                                                    sand_registered=sand_registered, resume_drop=bool(drop_count),
                                                    resume_double_drop=drop_count == 2,
                                                    # Only a preceding level cut admits this
                                                    # alternative. A repeated descent keeps its
                                                    # original departure timing contract.
                                                    allow_soft_departure=drop_count == 1 and footing is CutFooting.LEVEL)
                    return finish_frontier(view, frontier_goal, start, self.opening.ready, self.opening.look,
                                           terminal=terminal, forward_history=history,
                                           budget=budget, max_frames=limit, resume_drop=bool(drop_count),
                                           _same_height=type(sand_registered) is RegisteredHalo,
                                           sand_registered=sand_registered)
                except NoDryMotion as error:
                    _with_plan_failure(error, index, "motion_compile", "candidate_refused")
                    raise

            def frontier(*, resume_drop=False, backing=None):
                return propose_frontier(
                    all_clean if backing is not None else clean, self.terrain.queries, self.terrain.allows,
                    frontier_goal, start, self.opening.ready, self.opening.look,
                    visited=frozenset(visited), budget=budget, remaining_frames=remaining,
                    remaining_ns=remaining_ns, terminal=terminal, forward_history=history,
                    resume_drop=resume_drop, strict_refusal=footing is not CutFooting.OTHER, backing=backing,
                    optional_backing=near_finish_extra | turn | ((backing_extra | higher) if backing is None else frozenset()),
                    higher_rows=higher_rows if higher and backing is None and not resume_drop
                    and not backing_extra and not has_registered_halo_candidate(clean, start[1]) else None)

            def finish_initial_near():
                # A complete, predeclared regional endpoint can finish the
                # original opening. Its extra owners are never available to
                # the incumbent frontier, backing, or subsequent cuts.
                if (not near or index != 0 or terminal is not None or not near_finish_extra
                        or near_finish_column is None or not budget.remaining or not self.current()
                        or not goal._contains_column(near_finish_column)):
                    return None
                target = (near_finish_column[0], start[1], near_finish_column[1])
                scope = standing_box(start, target).owners
                if (not near_finish_extra <= scope <= query.owners & observed.keys()
                        or scope & (higher | backing_extra)):
                    return None
                view = {pos: observed[pos] for pos in scope}
                try:
                    budget.spend()
                    if fit_standing(target, target, view) is not TerrainFit.CLEAR:
                        return None
                    candidate = finish_frontier(view, near_finish_column, start,
                        self.opening.ready, self.opening.look, terminal=None, forward_history=(),
                        budget=budget, max_frames=limit, _same_height=True)
                    if (candidate is not None and candidate.dependencies & near_finish_extra
                            and candidate.dependencies <= scope):
                        return candidate
                except (NoDryRoute, NoDryMotion):
                    # The previously charged incumbent proposal, if any,
                    # still owns its original disjoint continuation proof.
                    return None
                return None

            def finish_initial_height(height):
                # Reuse a complete ordinary endpoint in this original read,
                # after an existing valid single-rise continuation. Never
                # borrow backing, shoulder, or higher-only owner rows.
                if (not near or type(opening_cut) is not InitialFrontier or index != 0
                        or terminal is not None or backing_extra or not budget.remaining
                        or not self.current() or not self.terrain.allows(query)):
                    return None
                scope = query.owners - query.opening_fringe - higher - near_finish_extra
                if not scope <= clean.keys():
                    return None
                view = {pos: clean[pos] for pos in scope}
                if (fit_standing(start, start, view) is not TerrainFit.CLEAR
                        or has_registered_halo_candidate(clean, start[1])):
                    return None
                time_left_ns = self.available_ns
                frame_limit = min(limit, time_left_ns//TICK_PERIOD_NS)
                if frame_limit <= 0:
                    return None
                try:
                    candidate = finish_near_frontier(view, goal, start, self.opening.ready,
                        self.opening.look, terminal=None, forward_history=(), budget=budget,
                        max_frames=frame_limit, goal_height=height)
                except (NoDryRoute, NoDryMotion):
                    # A failed optional finish cannot revoke the original
                    # already proved continuation.
                    return None
                if candidate is not None and candidate.dependencies <= scope:
                    available_ns = self.available_ns
                    if len(candidate.frames)*TICK_PERIOD_NS <= available_ns:
                        return candidate
                return None

            choice = select_cut(
                finish, frontier, finish_initial_near,
                footing=footing, start=start, current=self.current, near=near,
                initial=index == 0 and terminal is None, has_terminal=terminal is not None,
                clean=clean, query=query, dirty=self.terrain.dirty, fringe=near_finish_extra,
                registered=self.terrain.registered, backing_extra=backing_extra,
                final_cut=self.terrain.count >= 5 and remaining > 1 and remaining_ns > 0,
                budget=budget,
            )
            proposal = choice.continuation
            if proposal is not None:
                next_start = proposal.route.cells[-1]
                required = choice.next_owners(
                    start, frontier_goal, visited, remaining, self.terrain.allows,
                )
                if (choice.can_finish_opening_rise and near and index == 0 and terminal is None
                        and not backing_extra):
                    local = finish_initial_height(start[1] + 1)
                    if local is not None:
                        choice = CutChoice(local)
                        proposal = None
                if proposal is not None:
                    if self.terrain.count >= 5:
                        raise NoDryRoute("frontier_scope_unavailable")
                    self.terrain.declare(proposal.next_query, required)
            if proposal is None:
                choice.check_finish(start, frontier_goal)
            next_footing = choice.landing_from(footing, terminal, backing_extra)
            needed, frames = choice.proof.dependencies, choice.proof.frames
            self._promote_owners(needed, observed if choice.uses_opening_fringe else higher_rows)
            yield Leg(frames, settle=proposal is not None)
            if proposal is None:
                return
            footing = next_footing
            visited.add(start)
            start = next_start
