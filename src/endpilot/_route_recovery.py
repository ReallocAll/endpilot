"""Action-local movement failures, advisory replanning and descent handoffs."""

from __future__ import annotations

from dataclasses import dataclass
from math import dist
from typing import TYPE_CHECKING

from ._navigation_goals import _is_gap_jump
from .navigation import Cell, FootGoal, NavigationEvent, NavigationPlan, NavigationResult, _matches_by_cell

if TYPE_CHECKING:
    from ._navigation_search import DetourProgress
    from ._terrain_proof import TerrainProof


def route_capabilities(actor, world, *, owns_sneak=False):
    return (actor._sprint_key, actor._sneaking and not owns_sneak,
            actor._standard_ground_motion(world.blocks, owns_sneak=owns_sneak),
            actor._navigation_ascent_boost(world.blocks),
            actor._water_ready() if world.rules.allow_swimming else None)


def window_capabilities(actor, world):
    return route_capabilities(actor, world), actor._can_plan_parkour(world.blocks, world.rules)


def walk_failure_stamp(actor, world, graph, pose):
    return _WalkFailureStamp(graph.origin, graph.allow_gap, graph.allow_short_descent,
                                graph.allow_parkour, route_capabilities(actor, world), pose)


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
    unreported: bool = False
    handoff_eligible: bool = False


class RouteRecovery:
    """Action-local advisory failures and a one-use replan certificate.

    Retain each refused outgoing edge for the current stance. A changed
    observation expires only the evidence it invalidates. Deferral can
    influence search but never authorizes input or confirms release.
    """

    def __init__(self, owner):
        self.owner = owner
        self._failures: dict[tuple[Cell, Cell], _WalkFailure] = {}
        self._certificate: tuple[NavigationPlan, tuple[Cell, Cell], tuple[_WalkFailure, ...]] | None = None
        self._handoff_used = False
        self._progress_position = None
        self._probed = False
        self.probe_pending = False

    def note_motion(self):
        """A plan or a changed terrain revision is not movement."""
        position = self.owner.actor.input_position
        if position is not None and (self._progress_position is None or dist(self._progress_position, position) >= .5):
            self._progress_position = position
            self._progress_time = self.owner.budget.loop.time()
            self._probed = self.probe_pending = False

    def stalled(self):
        return (not self._probed and self._progress_position is not None
                and self.owner.world.rules.prefer_feasible_ordinary
                and self.owner.budget.loop.time() - self._progress_time >= 2.5)

    def settle_bank(self):
        """Let a stopped swimmer sink onto the shelf before trying to climb."""
        if not self.stalled():
            return False
        self._probed = True
        self.announce_recovery()
        return True

    def retire_stalled_search(self, detour: DetourProgress, *, approach=False) -> bool:
        """Redirect a running dry search in place, or retire it for a probe."""
        run = self.owner
        rules = run.world.rules
        if (not self.stalled()
                or rules.max_digs != 0 or rules.max_placements != 0 or run.has_passage_permissions
                or rules._ordinary_steps_only
                or run.world.window_origins is None or not _matches_by_cell(run.goal_spec.goal)
                or run.goal_spec.pickup is not None or run.goal_spec.follow_wake is not None
                or run.controls.release_input or run.controls.release_sneak
                or run.budget.expanded >= rules.max_expansions or run.budget.remaining <= 0):
            return False
        if approach:
            # Before the first movement, the approach cannot have stalled
            # in transit. Keep the expansions already spent on its exit.
            if not run.budget.movement_frames_handed_off:
                return False
            # Still short of the forecast origin. Retire only speculative
            # work, leaving the live approach to recheck its next edge.
            self._probed = True
            self.announce_recovery()
            return True
        # Pending exits preclude a restart. A running walk-only proof can
        # still prefer unseen ground without discarding its required exits.
        pending = run.edits.resume_handoffs
        if pending and not (detour.active and all(h.detour and h.before_edit for h in pending)):
            return False
        self._probed = True
        if detour.active:
            detour.favor_unseen = True
            self.announce_recovery()
            return False
        self.probe_pending = True
        return True

    def take_probe(self):
        if not self.probe_pending:
            return False
        self.probe_pending = False
        self.announce_recovery()
        return True

    def announce_recovery(self):
        run = self.owner
        notify = run.callbacks.emit_event
        if notify is not None:
            notify(NavigationEvent("recovery", run.goal_spec.goal))
            run.check_active()

    @property
    def search_filter(self):
        # An empty filter also restores straight-line search and previews.
        if self._failures:
            graph = self.owner.world.graph
            self._failures = {edge: record for edge, record in self._failures.items()
                              if self.probe(graph, edge) is not None}
        return self.probe if self._failures else None

    def _launch_stamp(self, graph):
        run = self.owner
        pose = (run.reports.pose_generation, run.actor._positions.sequence,
                run.reports.observed_ground, run.actor.input_position, run.motion.velocity,
                run.actor._ordinary_prediction_pose())
        return walk_failure_stamp(run.actor, run.world, graph, pose)

    def probe(self, graph, edge):
        """Offer only current evidence to the advisory search pass."""
        record = self._failures.get(edge)
        if record is None or not record.reads.current:
            return None
        if record.unreported:
            actor, world = self.owner.actor, self.owner.world
            pose = actor._unreported_ground_pose(world.blocks)
            if pose is None or world.ordinary_departure() is not None:
                return None
            stamp = walk_failure_stamp(actor, world, graph, pose)
        else:
            stamp = self._launch_stamp(graph)
        return record if record.stamp == stamp else None

    def reject_launch(self, source: Cell, destination: Cell, reads: TerrainProof,
                      *, recheck_unknown=False) -> NavigationResult | str:
        """Drivers call this only before submitting any crossing input."""
        run = self.owner
        if (not run.unassisted_route or run.has_passage_permissions or not reads.current
                or not (reads.cells or reads.sections or reads.coverage)
                or run.actor._foot_cell(run.actor.input_position) != source
                or not run.surfaces.at_center(source, *run.actor.input_position[::2])
                or run.actor._supported_stop_feet(run.world.blocks, owner="navigation") is None):
            if recheck_unknown:
                return "edge_unavailable"
            return run.abandon("unknown", "edge_unavailable")
        edge = source, destination
        stamp = self._launch_stamp(run.world.graph)
        prior = self.probe(run.world.graph, edge)
        if prior is not None and not prior.unreported:
            # Search retried the original edge after exhausting alternatives.
            return run.abandon("unknown", "edge_unavailable")
        self._failures[edge] = _WalkFailure(edge, stamp, reads)
        return "edge_unavailable"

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

    @property
    def descent_recovery_route(self):
        run = self.owner
        rules = run.world.rules
        return (isinstance(run.cursor.goal, FootGoal) and rules.max_digs == rules.max_placements == 0
                and not run.has_passage_permissions and run.unassisted_route
                and run.cursor.plan.status == "found")

    def proved_descent_handoff(self, source, landing):
        run = self.owner
        certificate = self.handoff_for(run.cursor.plan, (source, landing))
        if certificate is None or not self.descent_recovery_route or run.world.ordinary_departure() is not None:
            return False
        pose = run.actor._unreported_ground_pose(run.world.blocks)
        return pose is not None and self.motion_current(
            certificate, route_capabilities(run.actor, run.world), pose)

    def unresolved_walk_cycle(self, source, destination, status, *, live_departure):
        run = self.owner
        if status is not None or not live_departure or not run.unassisted_route:
            return None
        gap = _is_gap_jump(source, destination)
        if not gap and (source[1] - destination[1] != 1
                        or max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) != 1):
            return None
        graph = run.world.graph
        pose = run.actor._unreported_ground_pose(run.world.blocks)
        if pose is None or run.world.ordinary_departure() is not None:
            return None
        edge = source, destination
        prior = self.probe(graph, edge)
        if prior is not None and prior.unreported:
            # Repeating a live refusal after advisory search is a cycle,
            # independent of how many alternate departures were attempted.
            return lambda: self.probe(run.world.graph, edge) is prior

        blocks = run.world.blocks
        reads = blocks.terrain_proof()
        with blocks._track_navigation_terrain(reads):
            if (graph.uses_tread(source, destination) or graph.uses_traversal(source, destination)
                    or graph.edge(source, destination, allow_ordinary=False) is not False):
                return None
            # A missing live launch can short-circuit geometry checks. Watch
            # the footprint too, including cells outside the two endpoints.
            for x in range(min(source[0], destination[0]) - 1, max(source[0], destination[0]) + 2):
                for z in range(min(source[2], destination[2]) - 1, max(source[2], destination[2]) + 2):
                    for y in range(destination[1] - 1, source[1] + 3):
                        blocks.observed_block((x, y, z))
                        blocks.observed_block((x, y, z), layer=1)
        stamp = walk_failure_stamp(run.actor, run.world, graph, pose)
        self._failures[edge] = _WalkFailure(edge, stamp, reads, unreported=True,
                                            handoff_eligible=not gap and self.descent_recovery_route)
        return None

    def invalidate_walk_leg(self, source, destination, status, *, live_departure):
        run = self.owner
        cycle_current = self.unresolved_walk_cycle(source, destination, status, live_departure=live_departure)
        revision = run.world.blocks._navigation_revision
        run.invalidate("edge_unavailable")
        if cycle_current is not None:
            ended = run.interrupted()
            if ended is not None:
                return ended
            if (run.budget.remaining > 0 and run.budget.expanded < run.world.rules.max_expansions
                    and revision == run.world.blocks._navigation_revision and cycle_current()):
                return run.outcome("unknown")
        return None
