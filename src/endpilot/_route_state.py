"""Navigation progress, action evidence and scoped packet notifications."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from ._route_direct import WindowPreview
    from ._water_terrain import _WadingShore
    from ._movement_idle import UnreportedGroundContact
    from ._movement_entity_approach import PickupTarget

from ._route_pacing import WalkPacing
from ._route_execution import ActiveRoute, _FollowWait, RouteCandidate
from .blocks import Blocks
from .navigation import Cell, NavigationEvent, NavigationEdit, NavigationEditReceipt, NavigationGoal, NavigationPassage, NavigationPlan, NavigationRules, Point
from ._navigation_goals import _GoalState
from ._navigation_graph import _StandingGraph


@dataclass(frozen=True, slots=True)
class SurfaceHeight:
    """The actual traversed surface, including its release geometry."""

    kind: str
    measure: Callable
    key: Any = None
    contact_sweep: Callable | None = None
    traversal: bool = False
    ice_at: Callable[[Point], bool] | None = None

    def __call__(self, *args, **kwargs):
        return self.measure(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class GroundSweep:
    """Checked coast policy; kind describes geometry, not method identity."""

    kind: str
    validate: Callable

    def __call__(self, *args, **kwargs):
        return self.validate(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class ReleaseGeometry:
    """Geometry owned by the actual ground-input handoff."""

    height: SurfaceHeight | None = None
    sweep: GroundSweep | None = None
    direct: bool | None = None
    ice: bool | None = None
    retain: bool = False
    stationary_control: bool = False
    walkoff: bool = False


CONTROL_RELEASE = ReleaseGeometry(retain=True, stationary_control=True)


@dataclass(slots=True, kw_only=True)
class InputState:
    """Pending release obligations and contact evidence retained until the corresponding submission."""

    _release_input: bool = False
    release_sneak: bool = False
    _geometry: ReleaseGeometry = ReleaseGeometry(direct=False, ice=False)
    unsettled_walkoff: tuple | None = None
    last_ground_release: tuple | None = None
    _contact: UnreportedGroundContact | None = None
    path_frames: tuple = ()

    @property
    def contact(self):return self._contact

    def bind_contact(self,reference):self._contact=reference

    @property
    def release_input(self) -> bool:
        return self._release_input

    @property
    def geometry(self) -> ReleaseGeometry:
        return self._geometry

    def resolved_geometry(self, geometry: ReleaseGeometry) -> ReleaseGeometry:
        if geometry.retain:
            return self.geometry
        return replace(geometry, direct=self.geometry.direct if geometry.direct is None else geometry.direct,
                       ice=self.geometry.ice if geometry.ice is None else geometry.ice)

    def select_release_geometry(self, geometry: ReleaseGeometry):
        """The actual/current coast proof may change without issuing input."""
        self._geometry = self.resolved_geometry(geometry)

    def clear_surface(self, *, retain_sweep=False, keep_entry=False, direct=None):
        sweep = self.geometry.sweep
        self._geometry = replace(self.geometry, height=None,
            sweep=sweep if retain_sweep or keep_entry and sweep is not None and sweep.kind == "entry" else None,
            direct=self.geometry.direct if direct is None else direct)

    def retire_sweep(self):
        self._geometry = replace(self.geometry, sweep=None)

    def finish_coast(self, *, ice=False):
        self._geometry = replace(self.geometry, ice=False) if ice else replace(self.geometry, direct=False)

    def record_ground(self, geometry: ReleaseGeometry):
        self._release_input = True
        self.select_release_geometry(geometry)

    def acknowledge_release(self):
        self._release_input = False

    def transfer_ground(self):
        self.acknowledge_release()
        self.clear_surface()


@dataclass(slots=True, kw_only=True)
class TravelState:
    """Footing and pacing carried across adjacent legs, including a corrected stance."""

    accepted_level: int
    use_ground_velocity: bool
    ladder_deck: tuple | None = None
    water_runout: tuple | None = None
    water_footing: tuple | None = None
    water_window_approach: tuple | None = None
    edge_entry: deque[Point] | None = None
    shore_entry: Any = None
    rolling: bool = False
    corner_corridor: Any = None
    last_cruise_corridor: Any = None
    recenter_corridor: Any = None
    recovered_sprint: Any = None
    sprint_start: tuple[int, int] | None = None
    sprint_corridor: Any = None
    dry_paced_step: tuple | None = None
    walk_origin: Point | None = None
    flat_walk_origin: tuple | None = None
    pacing: WalkPacing = field(default_factory=WalkPacing)
    skipped_corner: tuple | None = None
    direct_walk_failed: bool = False

    def land(self, level: int) -> None:
        self.accepted_level = level
        self.use_ground_velocity = True

    def reset_walk(self) -> None:
        """A verified transition ends the old cruise, even with a retained suffix."""
        self.corner_corridor = self.last_cruise_corridor = self.recenter_corridor = None
        self.skipped_corner = self.flat_walk_origin = self.walk_origin = None
        self.rolling = False

    def cruise(self, corridor) -> None:
        self.rolling = True
        self.last_cruise_corridor = corridor
        self.corner_corridor = self.recenter_corridor = None


@dataclass(slots=True, kw_only=True)
class RouteCursor:
    """Single owner of plan identity, notifications and the executable phase."""

    target: RouteTarget
    emit_event: Callable | None
    active: ActiveRoute | None = field(init=False, default=None)
    _serial: int = field(init=False, default=0)
    goal: NavigationGoal = field(init=False)
    preferred_goal: NavigationGoal | None = field(init=False)
    current_goal: _GoalState | None = None
    aimed_cell: Cell | None = None
    staging_window: bool = False
    preview: WindowPreview | None = None
    continuation: tuple[RouteCandidate, tuple] | None = None

    def discard_preview(self):
        if self.preview is not None:
            self.preview.job.close()
            self.preview = None

    def __post_init__(self):
        self.goal = self.target.goal
        self.preferred_goal = self.target.preferred_goal

    @property
    def plan(self) -> NavigationPlan | None:
        return None if self.active is None else self.active.plan

    @property
    def partial(self) -> bool:
        return self.plan is not None and self.plan.status == "partial"

    @property
    def movement_only(self) -> bool:
        plan = self.plan
        return plan is not None and not (plan.edits or plan.passages)

    @property
    def supported_detour(self) -> bool:
        """Local support may launch a step only on a still-proven walking segment."""
        return bool(self.partial and self.movement_only and not self.terrain_prefix
                    and self.active.candidate.current_detour_segment
                    and self.current_goal is not None and self.current_goal.fixed_walk_goal()
                    and self.plan.goal == self.current_goal.goal)

    def select_goal(self, plan: NavigationPlan) -> bool:
        """A preferred stance wins only with a complete route from this search."""
        if self.preferred_goal is None:
            return True
        preferred, self.preferred_goal = self.preferred_goal, None
        if plan.status == "found":
            self.goal = preferred
            return True
        return False

    def adopt(self, candidate: RouteCandidate, opened, *, crossing=False) -> ActiveRoute:
        active = ActiveRoute(candidate, self._serial + 1, opened, crossing=crossing)
        self._serial = active.identity
        self.discard_preview()
        self.continuation = None
        self.active = active
        self.aimed_cell = None
        return active

    @property
    def anchor(self):
        return None if self.active is None else self.active.anchor

    def land(self, cell):
        """Retain the confirmed head until the next edge or arrival check."""
        route = self.route
        if not route or route[0] != cell or not self.consume(route, cell, retain=True):
            raise RuntimeError("landing is outside the active route")

    @property
    def passage_pause(self):
        return self.active is not None and self.active.passage_pause

    @property
    def approach(self):
        return self.active.candidate.approach if self.active is not None else None

    @property
    def terrain_prefix(self):
        return self.active is not None and self.active.candidate.frontier is not None and self.approach is None

    @property
    def handoffs(self):
        return self.active.candidate.handoffs if self.active is not None else ()


    def report_considered(self, plan: NavigationPlan, *, adopted: bool) -> None:
        if self.emit_event is not None:
            self.emit_event(NavigationEvent("plan", self.target.goal, plan=plan, adopted=adopted))

    def retire(self, *, keep_continuation=False) -> NavigationPlan | None:
        """Silently relinquish a plan at a completed transition or handoff."""
        self.discard_preview()
        if not keep_continuation:
            self.continuation = None
        plan = self.plan
        self.active = None
        self.aimed_cell = None
        return plan

    def invalidate(self, reason) -> None:
        plan = self.retire()
        if self.emit_event is not None and plan is not None:
            self.emit_event(NavigationEvent("invalidated", self.target.goal, plan=plan, reason=reason))

    @property
    def route(self):
        active = self.active
        return active if active is not None and active.phase_active else None

    def consume(self, active: ActiveRoute, cell: Cell, *, retain=False) -> bool:
        return active is not None and self.route is active and active.consume_through(cell, retain=retain)

    def clear_route(self):
        active = self.active
        if active is not None:
            active.stop_phase()

    @property
    def action(self) -> NavigationEdit | NavigationPassage | None:
        return None if self.active is None else self.active.action


@dataclass(slots=True, kw_only=True)
class FollowState:
    """Failed search and wait evidence are valid only for the matching live stance."""

    parked: bool = False
    observed_target: bool = False
    follow_wait: _FollowWait | None = None


@dataclass(slots=True, kw_only=True)
class PassageState:
    """Click and pressure observations survive replans until transfer, restoration or cleanup."""

    passage_hold: bool = False
    blocked_passage_motion: int | None = None
    blocked_passage_brake: tuple | None = None
    opened_passages: dict = field(default_factory=dict)
    shared_passages: dict = field(default_factory=dict)
    deferred_shared_passages: set = field(default_factory=set)
    pressure_passages: dict = field(default_factory=dict)
    unrestored_passage: str | None = None
    passage_arrival: tuple | None = None
    passage_cleanup: ExitStack = field(default_factory=ExitStack)


@dataclass(slots=True, kw_only=True)
class EditState:
    """Confirmed costs and continuation across adoptions."""

    replacement: RouteCandidate | None = None
    route_hint: NavigationPlan | None = None
    resume_handoffs: tuple = ()
    confirmed_window_edit: bool = False
    digs: int = 0
    placements: int = 0
    edit_submitted: bool = False
    receipts: tuple[NavigationEditReceipt, ...] = ()

    @property
    def holding_dig(self) -> bool:
        return self.edit_submitted and self.receipts[-1].edit.kind == "dig"

    def submit(self, action: NavigationEdit, dimension_id: int) -> None:
        if not self.edit_submitted:
            self.receipts += (NavigationEditReceipt(action, dimension_id, "unconfirmed"),)
            self.edit_submitted = True

    def confirm_effect(self) -> None:
        if self.edit_submitted:
            self.receipts = (*self.receipts[:-1], replace(self.receipts[-1], effect="confirmed"))

    def confirm(self, action, handoffs, plan):
        # The confirmed edit invalidated the old terrain proof. Retain only
        # a proposed route, never an authorization to submit another edit.
        self.route_hint = plan if plan.edits[:1] == (action,) and not handoffs else None
        self.digs += int(action.kind == "dig")
        self.placements += int(action.kind == "place")
        self.edit_submitted = False
        self.confirmed_window_edit |= bool(handoffs)
        self.resume_handoffs = handoffs


@dataclass(slots=True, kw_only=True)
class JumpState:
    """Approach and touchdown evidence for gaps and parkour chains."""

    parkour_ground_cells: tuple[Cell, ...] = ()
    parkour_landing_stamp: tuple | None = None
    gap_walk_origin: tuple | None = None
    gap_offcenter_origin: tuple | None = None
    gap_entry_tail: tuple | None = None
    gap_tail_started: bool = False
    gap_side_corridor: tuple | None = None
    gap_side_frames: int = 0
    gap_recenter_leading: bool = False
    gap_recenter_ahead: Cell | None = None

    def begin_approach(self) -> None:
        self.gap_walk_origin = self.gap_offcenter_origin = self.gap_entry_tail = None
        self.gap_tail_started = False
        self.gap_side_corridor = None
        self.gap_side_frames = 0
        self.gap_recenter_leading = False
        self.gap_recenter_ahead = None


@dataclass(frozen=True, slots=True)
class WaterStart:
    level: int
    shelf: tuple[Cell, _WadingShore] | None = None


@dataclass(slots=True, kw_only=True)
class RouteWorld:
    """One live graph for all readers. Staged searches must not publish their graph."""

    blocks: Blocks
    graph: _StandingGraph
    rules: NavigationRules
    dimension: int
    epoch: int
    start: Cell
    window_origins: set[Cell] | None
    ordinary_departure: Callable
    water_start: WaterStart | None = None
    previous_origin: Cell | None = None
    missed_exit: tuple[Cell, Cell] | None = None

    @property
    def grass_path_walking(self):
        return self.graph.grass_path_walking

    @property
    def calibrated(self):
        return self.graph.allow_gap

    def direct_corridor(self, nodes, *, local_exit=False) -> bool:
        if self.graph.rules._ordinary_steps_only:
            return False
        # A local handoff transfers control in the first outside cell.
        # Keep its braking step level. Later changes of height belong to
        # the ordinary route drivers, not the straight crossing.
        if local_exit and any(cell[1] != nodes[0][1] for cell in nodes[1:3]):
            return False
        return self.graph.dry_steps(nodes, level=not local_exit)

    def advance_window(self, cell: Cell) -> None:
        if self.graph.origin != cell:
            self.previous_origin = self.graph.origin
        self.missed_exit = None
        self.window_origins.add(cell)
        self.graph.origin = cell

    def restart_window(self, cell: Cell) -> None:
        self.window_origins.clear()
        self.advance_window(cell)
        self.previous_origin = None

    def install(self, graph: _StandingGraph) -> None:
        graph.rules = self.rules
        graph.shared_passages = self.graph.shared_passages
        self.graph = graph


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteTarget:
    goal: NavigationGoal
    preferred_goal: NavigationGoal | None
    instances: dict
    follow_wake: asyncio.Event | None
    pickup: PickupTarget | None

    @property
    def pickup_descent(self):
        return self.pickup is not None and self.pickup.descent


@dataclass(slots=True)
class RouteSignals:
    """Live rendezvous with the packet reader, input clock and stop request."""

    observe_travel_position: Callable | None = None
    sprint_reset_walk_tick: int | None = None
    water_swim_tick: int | None = None
    parkour_control: asyncio.Timeout | None = None
    wake: asyncio.Event | None = None
    edit: asyncio.Task | None = None

    @contextmanager
    def track_position(self, observe):
        previous = self.observe_travel_position
        self.observe_travel_position = observe
        try:
            yield
        finally:
            self.observe_travel_position = previous

    @contextmanager
    def sprint_reset(self, last_walk_tick):
        previous = self.wake
        self.wake = previous or asyncio.Event()
        self.sprint_reset_walk_tick = last_walk_tick
        try:
            yield self.wake
        finally:
            self.sprint_reset_walk_tick = None
            self.wake = previous

    def watch_packets(self, packets, cleanup: ExitStack, wake=None) -> asyncio.Event:
        """Nested waits share the active route's subscriptions."""
        if self.wake is not None:
            return self.wake
        wake = self.wake = wake or asyncio.Event()
        cleanup.callback(setattr, self, "wake", None)

        def received(_):
            wake.set()

        cleanup.callback(packets.subscribe_raw(received))
        cleanup.callback(packets.subscribe_reader_end(received))
        return wake

    async def run_edit(self, action) -> asyncio.Task:
        """A stopped edit retains ownership through its last release packet.

        Return the completed task so the caller can apply its interruption
        and receipt rules before interpreting the result.
        """
        task = self.edit = asyncio.create_task(action)
        try:
            await asyncio.wait((task,))
            return task
        finally:
            self.cancel_edit()
            cancellation = None
            while not task.done():
                try:
                    await asyncio.wait((task,))
                except asyncio.CancelledError as error:
                    cancellation = error
            self.edit = None
            if not task.cancelled():
                task.exception()
            if cancellation is not None:
                raise cancellation

    def notify(self):
        if self.wake is not None:
            self.wake.set()

    def cancel_edit(self):
        if self.edit is not None and not self.edit.cancelling():
            self.edit.cancel()


# A new observation is required before another decision. Keep distinct from
# None (advance in this cycle) and a terminal NavigationResult.
RECHECK = object()


class RouteStep:
    """Scratch evidence for one traversal decision. Never reuse after replan."""

    __slots__ = (
        "aim",
        "carpet_overlap",
        "cell_x",
        "cell_z",
        "corner",
        "current",
        "current_y",
        "deck_walk",
        "descent_walk",
        "door_entry",
        "door_exit",
        "edge_pose",
        "extra",
        "idle_contact",
        "in_bounds",
        "moving_frame",
        "offset_tread",
        "paced_walk",
        "resuming",
        "send_slot_ns",
        "settled",
        "sprint_strip",
        "stance",
        "standing",
        "status",
        "traversal_standing",
        "tread_align",
        "tread_standing",
        "turning",
        "walk_input",
        "walk_pose",
        "water_walk",
        "wide_corner",
        "x",
        "y",
        "z",
    )
