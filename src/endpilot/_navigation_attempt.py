"""One explicit, short-lived search budget and its selected execution.

A public plan is an observation, never an executable route token. A proposal
can be consumed once by the attempt that actually made it.
"""
from __future__ import annotations

import asyncio
import math
from contextlib import closing
from dataclasses import dataclass, replace, field
from itertools import pairwise
from typing import Callable, Literal
from weakref import WeakSet

from ._movement_wire import InputSubmission
from ._navigation_moves import MoveSet
from .navigation import (
    AnyGoal, Cell, FootGoal, NavigationEditReceipt, NavigationGoal, NavigationPlan, NavigationResult,
    NavigationRules, Point, _matches_by_cell,
)


@dataclass(frozen=True, slots=True)
class NavigationRouteView:
    """Guards see a full route on adoption and its remaining suffix during execution.

    During a rolling crossing, nodes also includes the pending exit cell
    before the first crossing input. The plan retains its original identity.
    Edit receipts are a snapshot of submissions by this action across
    route changes. An unconfirmed submission is not evidence of success.
    Interaction checks outside navigation have no plan or cursor.
    """
    phase: Literal["planning", "adopted", "executing", "interaction"] = "interaction"
    plan: NavigationPlan | None = None
    feet: Point | None = None
    plan_id: int | None = None
    index: int = 0
    frames: int = 0
    expanded: int = 0
    pending_exit: Cell | None = None
    edit_receipts: tuple[NavigationEditReceipt, ...] = ()

    @property
    def nodes(self) -> tuple[Cell, ...]:
        if self.plan is None:
            return ()
        if self.phase != "executing":
            return self.plan.nodes
        suffix = self.plan.nodes[self.index:]
        return suffix if self.pending_exit is None else (*suffix, self.pending_exit)


@dataclass(frozen=True, slots=True)
class _RouteEvidence:
    blocks: object
    terrain: object
    pose: tuple
    contact_entry: bool
    offset_tread: bool
    stop_state: tuple

    def publish(self, actor, rules, plan, graph) -> NavigationProposal:
        if plan.edits:
            moves = MoveSet(graph, offset_tread=False, dig_ticks=None)
            towers = moves.tower_edges(plan.edits)
            for a, b in pairwise(plan.nodes):
                if a == plan.edits[0].stance:
                    graph = graph._for_edit_pass()
                if (a, b) not in towers and moves.dry_price(graph, a, b) is None:
                    return NavigationProposal(plan, None, "unsupported_edit_replay")
        failure = self.invalidated_by(actor, self.blocks, rules, phase="prepared", plan=plan)
        if failure is None:
            return NavigationProposal(plan, self)
        reason = ("input_owner_or_release_pending" if failure in ("owner", "stop")
                  else "prepared_route_invalid")
        return NavigationProposal(plan, None, reason)

    def invalidated_by(self, actor, blocks, rules, *,
                       phase: Literal["prepared", "claim", "active"], plan: NavigationPlan) -> str | None:
        """Read the same evidence at publication, claim and first use."""
        owned = phase != "prepared"
        if self.blocks is not blocks:
            return "blocks"
        if phase == "active":
            # Starting this owner retires the previously completed stop.
            if actor._active_done is None or actor._stop_requested:
                return "owner"
        elif not actor._prepared_route_idle(owned=owned):
            return "owner"
        elif self.stop_state != (actor._stop_requested, actor._completed_stop_pose):
            return "stop"
        if not self.terrain.current:
            return "terrain"
        current = actor._planning_pose(blocks, rules, owned=owned)
        if current != self.pose and (
                not owned or self.stop_state[0] or self.contact_entry or self.offset_tread
                or not actor._same_level_launch(blocks, plan, self.pose, current)):
            return "pose"
        return None


@dataclass(frozen=True, slots=True, weakref_slot=True, eq=False)
class NavigationProposal:
    plan: NavigationPlan
    _proof: _RouteEvidence | None = field(repr=False, compare=False)
    reason: str | None = None

    def _accepts_goal(self, selected: NavigationGoal) -> bool:
        """A cell-only search can commit to its witnessed endpoint across replans."""
        goal = self.plan.goal
        return (selected == goal or isinstance(goal, AnyGoal) and selected in goal.goals
                or isinstance(selected, FootGoal) and selected.position == self.plan.endpoint
                and self.plan.status == "found" and _matches_by_cell(goal))

    @property
    def executable(self) -> bool:
        return self._proof is not None and self.plan.status == "found" and not self.plan.edits

    @property
    def can_execute_with_edits(self) -> bool:
        """An edited candidate eligible for live replay under its search rules."""
        return self._proof is not None and bool(self.plan.edits)

    @property
    def can_preserve_ordinary_route(self) -> bool:
        """Whether this proposal supports strict dry graph steps at execution."""
        if not self.executable:
            return False
        rules = self.plan.rules
        if rules._ordinary_steps_only:
            return True
        if (rules.allow_swimming or rules.allow_parkour or rules.allow_open_doors
                or rules.open_passages or rules.pressure_passages):
            return False
        return all(rules._ordinary_step(a, b) for a, b in pairwise(self.plan.nodes))


@dataclass(slots=True, kw_only=True)
class NavigationBudget:
    """Single frame and search ledger. Neutral frames consume time without counting as motion."""

    allowance: int
    deadline: float | None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop)
    submitted: int = 0
    expanded: int = 0
    passage_clicks: int = 0
    input_frames_handed_off: int = 0
    movement_frames_handed_off: int = 0
    release_frames_handed_off: int = 0
    cleanup_ticks_charged: int = 0
    input_phase: Literal["idle", "moving", "draining"] = "idle"

    @property
    def charged_ticks(self):
        return self.input_frames_handed_off + self.passage_clicks

    @property
    def remaining(self):
        return self.allowance - self.charged_ticks

    def restrict(self, ticks, timeout):
        if ticks is not None:
            self.allowance = min(self.allowance, self.charged_ticks + ticks)
        if timeout is not None:
            self.deadline = min(self.deadline, self.loop.time() + timeout)

    def settle_input(self, *, released):
        self.input_phase = "idle" if released else "draining"

    @classmethod
    def start(cls, ticks: int, timeout: float) -> NavigationBudget:
        if type(ticks) is not int or ticks < 0 or not 0 <= timeout < math.inf:
            raise ValueError("ticks must be a nonnegative integer and timeout finite and nonnegative")
        return cls(allowance=ticks, deadline=asyncio.get_running_loop().time() + timeout)

    @property
    def budget_ticks_charged(self) -> int:
        return self.charged_ticks-self.cleanup_ticks_charged

    def account_result(self, result: NavigationResult, *, input_attempted: bool,
                       movement_attempted: bool) -> NavigationResult:
        """Attach this attempt's submission and handoff totals, including release."""
        return replace(result, input_attempted=input_attempted, movement_attempted=movement_attempted,
                       charged_ticks=self.charged_ticks, input_frames_handed_off=self.input_frames_handed_off,
                       movement_frames_handed_off=self.movement_frames_handed_off,
                       release_frames_handed_off=self.release_frames_handed_off,
                       budget_ticks_charged=self.budget_ticks_charged, cleanup_ticks_charged=self.cleanup_ticks_charged)

    def expired(self) -> bool:
        return self.deadline is not None and self.loop.time() >= self.deadline

    def fits(self, ticks: int) -> bool:
        """Reserve room for a whole maneuver without debiting unsubmitted frames."""
        return self.remaining >= ticks and (
            self.deadline is None or self.loop.time() + ticks * 0.05 <= self.deadline
        )

    def track_search(self, steps):
        """Search reports cumulative work per run. Charge before any suspension."""
        base = self.expanded
        with closing(steps):
            while True:
                try:
                    self.expanded = base + next(steps)
                except StopIteration as done:
                    self.expanded = base + done.value.expanded
                    return done.value
                yield

    def submission(self, moving, *, business=True, check=None, handoff=None, receipt=None):
        """One debit per wire entry. Only transport return confirms the moving frame."""
        def account(tick, displaced):
            self._charge_frame(moving, business=business)
            self.input_phase = "moving" if business else "draining"
            if handoff is not None:
                handoff(tick, displaced)

        return InputSubmission(check, account, lambda _: self._confirm_frame(moving), receipt)

    def _charge_frame(self, moving: bool, *, business=True) -> None:
        if not business and (self.remaining <= 0 or self.expired()):
            self.cleanup_ticks_charged += 1
        self.input_frames_handed_off += 1
        self.movement_frames_handed_off += int(moving)
        self.release_frames_handed_off += int(not business)

    def _confirm_frame(self, moving: bool) -> None:
        self.submitted += int(moving)

    def charge_passage(self) -> None:
        self.passage_clicks += 1

    def admits(self, plan: NavigationPlan, *, start_eye: Point | None) -> bool:
        return (
            plan.status in ("found", "partial")
            and self.remaining >= 0
            and (self.remaining > 0 or (start_eye is not None and len(plan.nodes) == 1))
        )


class NavigationAttempt:
    """Prepare several static candidates, execute at most one within one budget."""

    def __init__(self, actor, blocks, *, rules: NavigationRules, ticks: int, timeout: float,
                 guard: Callable[[NavigationRouteView], bool] | None, interactions):
        if not isinstance(rules, NavigationRules):
            raise ValueError("expected NavigationRules")
        if guard is not None and not callable(guard):
            raise TypeError("guard must be callable")
        self._actor, self._blocks = actor, blocks
        self._world = blocks.dimension_id, actor._dimension_epoch
        self._base = self._rules = rules
        self._budget = NavigationBudget.start(ticks, timeout)
        self._guard, self._interactions = guard, interactions
        self._active = self._closed = False
        self._proposals: WeakSet[NavigationProposal] = WeakSet()

    @property
    def rules(self) -> NavigationRules:
        """Current search constraints, including additional step regions."""
        return self._rules

    @property
    def closed(self) -> bool:
        """Selection ends when execution claims a proposal or the caller closes it."""
        return self._closed

    @property
    def expanded(self) -> int:
        return self._budget.expanded

    @property
    def remaining_expansions(self) -> int:
        return max(0, self._rules.max_expansions - self._budget.expanded)

    @property
    def remaining_seconds(self):
        return max(0., self._budget.deadline - self._budget.loop.time())

    def _current(self):
        return (self._world == (self._blocks.dimension_id, self._actor._dimension_epoch)
                and not self._actor._server_disconnected and self._actor._can_send_input)

    def _require_idle(self):
        if self._budget.loop is not asyncio.get_running_loop() or self._closed or self._active:
            raise RuntimeError("navigation attempt is closed or already active")

    def owns(self, proposal: NavigationProposal) -> bool:
        """Membership only. Pose, owner and terrain are checked at execution."""
        return isinstance(proposal, NavigationProposal) and proposal in self._proposals

    def set_rules(self, rules: NavigationRules) -> None:
        """Replace additional planning constraints without restarting the budget."""
        self._require_idle()
        base = self._base.step_regions
        if (rules.step_regions[:len(base)] != base
                or replace(rules, step_regions=base) != self._base):
            raise ValueError("only extra step regions may change")
        if rules != self._rules:
            self._proposals.clear()
            self._rules = rules

    def _planning_allowed(self):
        if not self._current():
            return False
        return self._guard is None or self._guard(
            NavigationRouteView("planning", feet=self._actor.state.feet_position)) is True

    @staticmethod
    def _validate_limits(timeout, max_expansions):
        if timeout is not None and not 0 <= timeout < math.inf:
            raise ValueError("timeout must be finite and nonnegative")
        if max_expansions is not None and (type(max_expansions) is not int or max_expansions < 0):
            raise ValueError("max_expansions must be nonnegative")

    def _expansion_limit(self, requested):
        remaining = self.remaining_expansions
        return remaining if requested is None else min(remaining, requested)

    async def prepare(self, goal: NavigationGoal, *, max_expansions: int | None = None,
                      timeout: float | None = None) -> NavigationProposal:
        self._validate_limits(timeout, max_expansions)
        self._require_idle()
        self._active = True
        try:
            cap = self._expansion_limit(max_expansions)
            deadline = self._budget.deadline if timeout is None else min(self._budget.deadline, self._budget.loop.time()+timeout)
            if not cap or self._budget.loop.time() >= deadline:
                plan = NavigationPlan(goal, self._rules, self._world[0], None, "budget")
                proposal = NavigationProposal(plan, None, "attempt_budget")
            elif not self._planning_allowed():
                plan = NavigationPlan(goal, self._rules, self._world[0], None, "unknown")
                proposal = NavigationProposal(plan, None, "guard_or_session_changed")
            else:
                proposal = await self._actor._cooperative_navigation_plan(
                    self._blocks, goal, replace(self._rules, max_expansions=cap),
                    edit_resources=self._interactions.resources, deadline=deadline,
                    budget=self._budget, planning_guard=self._planning_allowed)
            self._proposals.add(proposal)
            return proposal
        finally:
            self._active = False

    def endpoint_proposal(self, partial: NavigationProposal) -> NavigationProposal | None:
        """Select the end of a partial walk as a separate destination without searching again."""
        self._require_idle()
        if not self.owns(partial):
            raise ValueError("proposal does not belong to this attempt")
        plan = partial.plan
        if plan.status != "partial" or partial._proof is None:
            return None
        endpoint = replace(plan, goal=FootGoal(plan.endpoint), status="found", matches=())
        selected = NavigationProposal(endpoint, partial._proof)
        self._proposals.add(selected)
        return selected

    async def execute(self, proposal: NavigationProposal, *, goal: NavigationGoal | None = None,
                      on_plan=None, on_event=None, route_guard=None, preserve_ordinary_route: bool = False,
                      allow_edits: bool = False,
                      ticks: int | None = None, timeout: float | None = None, max_expansions: int | None = None) -> NavigationResult:
        """Consume one proposal. Opting into edits authorizes the rules across replans."""
        if type(allow_edits) is not bool:
            raise TypeError("allow_edits must be a bool")
        if allow_edits and (preserve_ordinary_route or not proposal.can_execute_with_edits):
            raise ValueError("allow_edits requires an editable proposal without strict walk constraints")
        if type(preserve_ordinary_route) is not bool:
            raise TypeError("preserve_ordinary_route must be a bool")
        if ticks is not None and (type(ticks) is not int or not 0 <= ticks <= self._budget.remaining):
            raise ValueError("execution ticks must fit the attempt")
        self._validate_limits(timeout, max_expansions)
        self._require_idle()
        self._active = True
        try:
            if not self.owns(proposal):
                raise ValueError("proposal does not belong to this attempt")
            selected = proposal.plan.goal if goal is None else goal
            if not proposal._accepts_goal(selected):
                raise ValueError("goal was not a candidate of the prepared search")
            if preserve_ordinary_route and proposal.executable and not proposal.can_preserve_ordinary_route:
                raise ValueError("the prepared route does not support ordinary dry steps")
            self._closed = True
            self._proposals.clear()
            if self.remaining_seconds <= 0:
                return NavigationResult("budget", 0, expanded=self._budget.expanded, reason="attempt_budget",
                                        input_attempted=False, movement_attempted=False)
            if not allow_edits and proposal.can_execute_with_edits:
                return NavigationResult("rejected", 0, expanded=self._budget.expanded, reason="edits_not_authorized",
                                        input_attempted=False, movement_attempted=False)
            if not self._current() or proposal._proof is None or proposal.plan.status != "found":
                return NavigationResult("unknown", 0, expanded=self._budget.expanded,
                                        reason=proposal.reason or "prepared_route_unavailable",
                                        input_attempted=False, movement_attempted=False)
            def continuing(view: NavigationRouteView):
                return (self._current()
                        and (self._guard is None or self._guard(view) is True)
                        and (route_guard is None or route_guard(view) is True))

            rules = self._rules
            if not allow_edits:
                rules = replace(rules, max_digs=0, max_placements=0,
                                preserve_ordinary_route=rules.preserve_ordinary_route or preserve_ordinary_route)
            if rules != self._rules:
                plan = replace(proposal.plan, rules=rules._bind_dimensions(self._world[0]))
                proposal = replace(proposal, plan=plan)
            execution_rules = replace(rules, max_expansions=self.expanded+self._expansion_limit(max_expansions))
            self._budget.restrict(ticks, timeout)
            return await self._actor.navigate(
                self._blocks, selected, execution_rules, self._budget,
                on_plan=on_plan, on_event=on_event,
                route_guard=continuing if self._guard is not None or route_guard is not None else None,
                interactions=self._interactions, prepared=proposal,
            )
        finally:
            self._active = False

    def close(self):
        if self._active:
            raise RuntimeError("cannot close an active navigation attempt")
        self._proposals.clear()
        self._closed = True
