"""Interpret a navigation plan as a bounded phase for the movement owner."""

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import TYPE_CHECKING, Literal

from ._navigation_attempt import NavigationRouteView
from .navigation import (
    Cell, NavigationEdit, NavigationEvent, NavigationGoal, NavigationPassage, NavigationPlan, NavigationResult,
    Point,
)

if TYPE_CHECKING:
    from .blocks import Blocks
    from ._terrain_proof import TerrainProof
    from ._route_recovery import _WalkFailure
    from .movement import Movement
    from ._navigation_graph import _StandingGraph
    from ._navigation_goals import _GoalState
    from ._navigation_edits import _TerrainFrontier


def selected_walk_reads(graph, goal, plan, initial, searched, expired, *, forecast_step=None):
    """Narrow a current search to the launch and the selected route.

    Never rebuild a stale proof from the latest blocks. Even a change
    followed by a reversal during planning must remain visible.
    """
    if initial is None or not searched.current or len(plan.nodes) < 2:
        return None
    blocks = graph.blocks
    with blocks._track_navigation_terrain(initial), blocks._cache_navigation_blocks():
        if not blocks.terrain.cruise_stance(plan.start):
            return None
        for a, b in pairwise(plan.nodes):
            if expired() or not blocks.terrain.cruise_stance(b):
                return None
            level = a[1] == b[1] and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1
            if not level and (forecast_step is None or not forecast_step(graph, a, b)):
                return None
            if graph.edge(a, b) is not True:
                return None
        if plan.status == "partial":
            # The next search starts here. Preserve evidence for progress and
            # one usable exit, without depending on every explored branch.
            metric = graph._window_metric(goal, start=plan.start)
            if metric is None or metric(plan.endpoint) >= metric(plan.start):
                return None
            return initial if graph.dry_window_exit(plan.endpoint) else None
        matched, faces = graph.check_goal(goal, plan.endpoint)
        return initial if matched is True and faces == plan.matches else None


@dataclass(frozen=True, slots=True)
class RouteCandidate:
    """Evidence belongs to one search. Only the selected candidate may change the live route."""

    plan: NavigationPlan
    stamp: tuple | None = None
    expected_eye: Point | None = None
    handoffs: tuple = ()
    graph: "_StandingGraph | None" = None
    follow: "_FollowSearchEvidence | None" = None
    descent_certificate: tuple | None = None
    frontier: "_TerrainFrontier | None" = None
    announced: bool = False
    wait_for_announcement: bool = False
    activation_reads: "TerrainProof | None" = None
    verified_points: tuple[Point | None, ...] = ()
    detour: "DetourPath | None" = None
    refused_launches: tuple["_WalkFailure", ...] = ()
    failure_reason: str | None = None

    @property
    def current_detour_segment(self) -> bool:
        return self.detour is not None and (self.activation_reads or self.detour.reads).current

    @property
    def needs_observation(self) -> bool:
        return self.frontier is not None and (self.announced or self.wait_for_announcement)

    @property
    def approach(self):
        return self.follow if self.follow is not None and self.follow.approach is self.plan else None


@dataclass(frozen=True, slots=True)
class DetourPath:
    """One complete search, exposed one window at a time in original cost coordinates."""

    plan: NavigationPlan
    reads: "TerrainProof"
    capabilities: tuple
    edit_proof: tuple | None = None

    def after(self, handoffs, graph: "_StandingGraph") -> RouteCandidate | None:
        passed, *remaining = handoffs
        # The first window containing an edit needs a fresh plan from the
        # actual stance. A walk-only recheck cannot prove a future edit.
        if self.plan.edits and (not remaining or not remaining[0].before_edit
                                or self.edit_proof is None or not self.reads.current):
            return None
        start = len(self.plan.nodes) - passed.remaining_nodes - 1
        end = -remaining[0].remaining_nodes if remaining else None
        cost = remaining[0].prefix_cost if remaining else self.plan.cost
        segment = replace(
            self.plan, start=passed.stance, nodes=self.plan.nodes[start:end],
            cost=cost - passed.prefix_cost, expanded=0, reused=True, edits=(),
            status="partial" if remaining else self.plan.status,
            matches=() if remaining else self.plan.matches,
        )
        reads = self.reads
        if not reads.current:
            # Backtracking towards an intermediate exit depends on the
            # entire proof, including the way forward past that exit.
            if self.plan.status == "partial":
                return None
            # The search also visited dead ends and the completed prefix.
            # A change there need not invalidate this window. Reprove only
            # ordinary dry steps whose costs depend solely on their deltas.
            window = graph._with_origin(segment.start)
            window.allow_water = False
            reads = window.blocks.terrain_proof()
            with window.blocks._track_navigation_terrain(reads):
                if not self._clear(window, segment.nodes, remaining):
                    return None
        return RouteCandidate(segment, handoffs=tuple(remaining), activation_reads=reads,
                              detour=self if remaining else None)

    @staticmethod
    def _clear(window, nodes, remaining):
        if window.rules._ordinary_steps_only or not all(map(window.blocks.terrain.cruise_stance, nodes)):
            return False
        for a, b in pairwise(nodes):
            if (abs(a[1] - b[1]) > 1 or abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1
                    or window.edge(a, b) is not True):
                return False
        if not remaining:
            return True
        exit_cell = remaining[0].next_cell
        x, _, z = nodes[-1]
        dx, dz = exit_cell[0] - x, exit_cell[2] - z
        return abs(dx) + abs(dz) == 1 and window._window_handoff_open(nodes[-1], exit_cell, dx, dz)


@dataclass(frozen=True, slots=True)
class _RouteActivationStamp:
    """The input anchor and terrain against which an adopted route was prepared."""

    origin: Point | None
    position_sequence: int
    pose_generation: int
    prediction_revision: int
    origin_revision: int
    teleport: int | None
    dimension_epoch: int
    terrain_revision: int

    @classmethod
    def capture(cls, actor: "Movement", blocks: "Blocks") -> "_RouteActivationStamp":
        return cls(
            actor.input_position, actor._positions.sequence, actor._reports.pose_generation, actor._reports.prediction_pose_revision,
            actor._positions.origin_revision, actor._reports.teleport_pending, actor._dimension_epoch,
            blocks._navigation_revision,
        )

    def changed_reason(self, current: "_RouteActivationStamp", reads=None) -> Literal["position_changed", "edge_unavailable"] | None:
        if (current.origin is not self.origin or current.position_sequence != self.position_sequence
                or current.pose_generation != self.pose_generation
                or current.prediction_revision != self.prediction_revision or current.origin_revision != self.origin_revision
                or current.teleport != self.teleport
                or current.dimension_epoch != self.dimension_epoch):
            return "position_changed"
        if reads is not None:
            return None if reads.current else "edge_unavailable"
        if current.terrain_revision != self.terrain_revision:
            return "edge_unavailable"
        return None

    def same_report_and_terrain(self, current: "_RouteActivationStamp") -> bool:
        """A submitted local neutral may move the input anchor, not the report."""
        return (current.position_sequence == self.position_sequence
                and current.pose_generation == self.pose_generation
                and current.prediction_revision == self.prediction_revision
                and current.teleport == self.teleport
                and current.dimension_epoch == self.dimension_epoch
                and current.terrain_revision == self.terrain_revision)


class ActiveRoute(Sequence[Cell]):
    """An adopted immutable plan, one monotonic cursor, one bounded phase."""

    def __init__(self, candidate: RouteCandidate, identity: int, opened: Collection[Cell] | None, *, crossing=False):
        self.candidate = candidate
        self.identity = identity
        self.movement_frames_at_adoption = 0
        self.pending_exit: Cell | None = None
        self.attempted_exit: tuple[Cell, Cell] | None = None
        self.index = 0
        self.phase_end: int | None = None
        self.action: NavigationEdit | NavigationPassage | None = None
        self.passage_pause = False
        self._at_head = True
        if opened is not None:
            self._bound_phase(opened)
        elif crossing:
            # Only the exit edge is committed. The next window owns the suffix.
            self.phase_end = 2

    @property
    def anchor(self):
        # A retained landing is both the anchor and the next cell to check.
        if not self.index:
            return self.plan.start if not self.plan.nodes else self.plan.nodes[0]
        return self.plan.nodes[self.index if self._at_head else self.index - 1]

    @property
    def plan(self):
        return self.candidate.plan

    def renew_edit(self, revised: RouteCandidate):
        """Refresh authority over the same edit without silently replacing the guard's path."""
        if not revised.plan.edits or revised.plan.edits[0] != self.action:
            raise ValueError("edit is outside the adopted phase")
        self.candidate = replace(self.candidate, stamp=revised.stamp, expected_eye=revised.expected_eye,
                                 activation_reads=revised.activation_reads, handoffs=revised.handoffs)

    def _bound_phase(self, opened_passages: Collection[Cell]) -> None:
        plan = self.plan
        # First stance wins. At the same stance the edit has priority.
        edit = plan.edits[0] if plan.edits else None
        passage = plan.passages[0] if plan.passages else None
        for i, cell in enumerate(plan.nodes):
            if edit is not None and cell == edit.stance:
                self.action = edit
            elif passage is not None and cell == passage.stance:
                self.action = passage
            elif cell in opened_passages and i + 1 < len(plan.nodes) and plan.nodes[i + 1] != cell:
                self.passage_pause = True
                self.phase_end = i + 2
                break
            else:
                continue
            self.phase_end = i + 1
            break
        else:
            self.phase_end = len(plan.nodes)

    def stop_phase(self) -> None:
        self.phase_end = None

    @property
    def phase_active(self):
        return self.phase_end is not None

    def __len__(self):
        return 0 if self.phase_end is None else self.phase_end - self.index

    def __getitem__(self, key):
        indices = range(self.index, self.index + len(self))
        selected = indices[key]
        if isinstance(selected, range):
            return tuple(self.plan.nodes[i] for i in selected)
        return self.plan.nodes[selected]

    def __iter__(self):
        start, end = self.index, self.index + len(self)
        return (self.plan.nodes[i] for i in range(start, end))

    def forward_walk_index(self, landing: Cell) -> int | None:
        """Find an unambiguous later node without crossing an action boundary."""
        plan = self.plan
        if (self.phase_end != len(plan.nodes) or self.pending_exit is not None
                or plan.edits or plan.passages or plan.status not in ("found", "partial")):
            return None
        try:
            index = plan.nodes.index(landing)
        except ValueError:
            return None
        if index <= self.index or plan.nodes.count(landing) != 1:
            return None
        return index

    def remaining_suffix(self, landing: Cell) -> "_RouteSuffix | None":
        plan = self.plan
        if (plan.status not in ("partial", "found") or plan.edits or plan.passages
                or self.phase_end != len(plan.nodes) or len(self) < 2 or self[0] != landing):
            return None
        return _RouteSuffix(self, self.index)

    def consume_through(self, cell: Cell, *, retain=False) -> bool:
        """Consume an actual completed prefix; never skip outside this phase."""
        if self.phase_end is None:
            return False
        try:
            index = self.plan.nodes.index(cell, self.index, self.phase_end)
        except ValueError:
            return False
        self._at_head = retain
        self.index = index + int(not retain)
        return True


class RouteGuardMonitor:
    """The running input scope owns one policy and its exact adopted suffix."""

    def __init__(self, actor, owner, guard):
        self.actor, self.owner = actor, owner
        self.guard = guard
        self.cursor = self.budget = self.edits = self.timer = None

    def attach(self, cursor, budget, edits):
        self.cursor, self.budget, self.edits = cursor, budget, edits

    def view(self, *, adopted=False):
        active = None if self.cursor is None else self.cursor.active
        plan = None if active is None else active.plan
        index = 0 if active is None else active.index
        origin = self.actor.input_position
        feet = None if origin is None else (origin[0], origin[1] - 1.62, origin[2])
        return NavigationRouteView(
            "planning" if plan is None else "adopted" if adopted else "executing",
            plan, feet,
            None if active is None else active.identity, index,
            0 if self.budget is None else self.budget.submitted,
            0 if self.budget is None else self.budget.expanded,
            pending_exit=None if active is None or adopted else active.pending_exit,
            edit_receipts=() if self.edits is None else self.edits.receipts,
        )

    def check(self, *, adopted=False):
        if self.actor._active_done is not self.owner or self.actor._stop_requested:
            return False
        try:
            view = self.view(adopted=adopted)
            if (self.guard(view) is True
                    and self.actor._active_done is self.owner and not self.actor._stop_requested):
                return True
        except (Exception, asyncio.CancelledError) as error:
            asyncio.get_running_loop().call_exception_handler({"message": "route guard failed", "exception": error})
        self.actor._request_motion_stop(self.owner)
        return False

    def poll(self):
        if self.check():
            self.timer = asyncio.get_running_loop().call_later(.15, self.poll)

    def close(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def result(self, *, reason=None):
        return NavigationResult("stopped" if reason is None else "unknown",
            0 if self.budget is None else self.budget.submitted,
            0 if self.budget is None else self.budget.expanded, reason=reason)


@dataclass(frozen=True, slots=True)
class _RouteSuffix:
    """A saved cursor boundary, independent of physical landing evidence."""

    active: ActiveRoute
    index: int

    @property
    def plan(self):
        return self.active.plan

    @property
    def endpoint(self):
        return self.plan.nodes[-1]

    def follows(self, source: Cell) -> bool:
        return self.index > 0 and self.plan.nodes[self.index - 1] == source

    def matches(self, route: ActiveRoute | None) -> bool:
        return route is self.active and route.index == self.index and route.phase_end == len(self.plan.nodes)


@dataclass(frozen=True, slots=True)
class _FollowSearchEvidence:
    """The failure and optional approach belong to this exact search result."""

    plan: NavigationPlan
    goal: "_GoalState"
    terrain_reads: "TerrainProof"
    approach: NavigationPlan | None
    source_position: Point | None
    equivalent_window: "_StandingGraph | None"


@dataclass(slots=True)
class _FollowWait:
    search: _FollowSearchEvidence
    position: Point
    checked_target: Point | None
