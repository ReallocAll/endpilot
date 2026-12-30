"""Interpret a navigation plan as a bounded phase for the movement owner."""

import asyncio
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from ._navigation_attempt import NavigationRouteView
from .navigation import (
    Cell, NavigationEdit, NavigationEvent, NavigationGoal, NavigationPassage, NavigationPlan, NavigationResult,
    Point,
)

if TYPE_CHECKING:
    from .blocks import Blocks, TerrainProof
    from .movement import Movement
    from ._navigation_graph import _StandingGraph
    from ._navigation_edits import _TerrainFrontier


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

    @property
    def needs_observation(self) -> bool:
        return self.frontier is not None and (self.announced or self.wait_for_announcement)

    @property
    def approach(self):
        return self.follow if self.follow is not None and self.follow.approach is self.plan else None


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
                                 handoffs=revised.handoffs)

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
        self.cursor = self.budget = self.timer = None

    def attach(self, cursor, budget):
        self.cursor, self.budget = cursor, budget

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
    target: Point | None
    terrain_reads: "TerrainProof"
    approach: NavigationPlan | None
    source_position: Point | None


@dataclass(frozen=True, slots=True)
class _FollowWait:
    search: _FollowSearchEvidence
    position: Point


@dataclass(frozen=True, slots=True)
class _WalkFailureStamp:
    origin: Cell
    allow_gap: bool
    allow_short_descent: bool
    allow_parkour: bool
    capabilities: tuple
    pose: tuple


@dataclass(frozen=True, slots=True, eq=False)
class _WalkFailure:
    edge: tuple[Cell, Cell]
    stamp: _WalkFailureStamp
    reads: "TerrainProof"


class _WalkRecoveryMemory:
    """Action-local advisory failures and a one-use replan certificate.

    Full stamps govern the last two descents or pickup jumps. Only a descent
    can supply a handoff certificate. A certified new plan or
    a detected cycle uses only the original motion and terrain evidence:
    its origin and route shape can have changed. Nothing here grants motion,
    defers a search unconditionally, or confirms a release.
    """

    def __init__(self):
        self._failures: deque[_WalkFailure] = deque(maxlen=2)
        self._certificate: tuple[NavigationPlan, tuple[Cell, Cell], tuple[_WalkFailure, ...]] | None = None
        self._handoff_used = False

    @property
    def has_failures(self) -> bool:
        return bool(self._failures)

    def clear_failures(self) -> None:
        self._failures.clear()

    def _matches(self, record: _WalkFailure, stamp: _WalkFailureStamp) -> bool:
        return record.stamp == stamp and record.reads.current

    def record(self, edge: tuple[Cell, Cell], stamp: _WalkFailureStamp,
               read_terrain: Callable[[], "TerrainProof"]) -> tuple[_WalkFailure, ...] | None:
        # A new observation replaces an invalid history. A search lookup
        # alone does not mutate the history or its certificate.
        if any(not self._matches(record, stamp) for record in self._failures):
            self.clear_failures()
        if len(self._failures) == 2:
            prior, other = self._failures
            if prior.edge == edge and other.edge != edge:
                source, other_source = edge[0], other.edge[0]
                if (source[1] == other_source[1]
                        and max(abs(source[0] - other_source[0]), abs(source[2] - other_source[2])) <= 1):
                    return prior, other
        self._failures.append(_WalkFailure(edge, stamp, read_terrain()))
        return None

    def deferred(self, edge: tuple[Cell, Cell], stamp: _WalkFailureStamp) -> _WalkFailure | None:
        return next((record for record in self._failures
                     if record.edge == edge and self._matches(record, stamp)), None)

    def motion_current(self, records: tuple[_WalkFailure, ...], capabilities: tuple, pose: tuple | None) -> bool:
        return all(record.stamp.capabilities == capabilities and record.stamp.pose == pose
                   and record.reads.current for record in records)

    def certify(self, plan: NavigationPlan, edge: tuple[Cell, Cell], records: tuple[_WalkFailure, ...]) -> None:
        self._certificate = plan, edge, records

    def handoff_for(self, plan: NavigationPlan | None, edge: tuple[Cell, Cell]) -> tuple[_WalkFailure, ...] | None:
        certificate = self._certificate
        if (self._handoff_used or certificate is None
                or certificate[0] is not plan or certificate[1] != edge):
            return None
        return certificate[2]

    def consume_handoff(self) -> None:
        """Only the movement owner's actual direct stop consumes the allowance."""
        self._handoff_used = True
