"""Action-local movement failures, advisory replanning and descent handoffs."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ._navigation_goals import _is_gap_jump
from .navigation import Cell, FootGoal, NavigationPlan, NavigationResult

if TYPE_CHECKING:
    from .blocks import TerrainProof


def route_capabilities(actor, world, *, owns_sneak=False):
    return (actor._sprint_key, actor._sneaking and not owns_sneak,
            actor._standard_ground_motion(world.blocks, owns_sneak=owns_sneak),
            actor._navigation_ascent_boost(world.blocks),
            actor._water_ready() if world.rules.allow_swimming else None)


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
    handoff_eligible: bool = False


class RouteRecovery:
    """Action-local advisory failures and a one-use replan certificate.

    Full stamps govern the last two descents or pickup jumps. Only a descent
    can supply a handoff certificate. A certified new plan or
    a detected cycle uses only the original motion and terrain evidence:
    its origin and route shape can have changed. Nothing here grants motion,
    defers a search unconditionally, or confirms a release.
    """

    def __init__(self, owner):
        self.owner = owner
        self._failures: deque[_WalkFailure] = deque(maxlen=2)
        self._certificate: tuple[NavigationPlan, tuple[Cell, Cell], tuple[_WalkFailure, ...]] | None = None
        self._handoff_used = False
        self._launch_failures: dict[tuple[Cell, Cell], _WalkFailure] = {}

    @property
    def search_filter(self):
        # Retire stale refusals before search. Keeping a no-op filter installed
        # would disable straight-line planning for all subsequent windows.
        if self._launch_failures:
            stamp = self._launch_stamp(self.owner.world.graph)
            self._launch_failures = {
                edge: record for edge, record in self._launch_failures.items()
                if self._matches(record, stamp)
            }
        return self.probe if self._failures or self._launch_failures else None

    def _launch_stamp(self, graph):
        run = self.owner
        pose = (run.reports.pose_generation, run.actor._positions.sequence,
                run.reports.observed_ground, run.actor.input_position, run.motion.velocity,
                run.actor._ordinary_prediction_pose())
        return walk_failure_stamp(run.actor, run.world, graph, pose)

    def probe(self, graph, edge):
        """Offer only current evidence to the advisory search pass."""
        record = self._launch_failures.get(edge)
        if record is not None and self._matches(record, self._launch_stamp(graph)):
            return record
        if not self._failures:
            return None
        actor, world = self.owner.actor, self.owner.world
        pose = actor._unreported_ground_pose(world.blocks)
        if pose is None or world.ordinary_departure() is not None:
            return None
        return self.deferred(edge, walk_failure_stamp(actor, world, graph, pose))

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
        prior = self._launch_failures.get(edge)
        if prior is not None and self._matches(prior, stamp):
            # Search tried the original edge after exhausting alternatives.
            return run.abandon("unknown", "edge_unavailable")
        self._launch_failures[edge] = _WalkFailure(edge, stamp, reads)
        return "edge_unavailable"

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
        self._failures.append(_WalkFailure(edge, stamp, read_terrain(), handoff_eligible=True))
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
        if status is not None or not live_departure:
            return None
        if _is_gap_jump(source, destination):
            # The search may have evaluated a future jump from a centered
            # pose. A live pickup still needs its own launch observation.
            if run.goal_spec.pickup is None or not run.unassisted_route:
                return None
        elif (not self.descent_recovery_route or source[1] - destination[1] != 1
                or max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) != 1):
            return None
        if (run.world.graph.uses_tread(source, destination)
                or run.world.graph.uses_traversal(source, destination)
                or run.world.ordinary_departure() is not None
                or run.world.graph.edge(source, destination, allow_ordinary=False) is not False):
            return None
        pose = run.actor._unreported_ground_pose(run.world.blocks)
        if pose is None:
            self.clear_failures()
            return None

        def read_terrain():
            reads = run.world.blocks.terrain_proof()
            # Watch the launch and landing footprint's local collision volume.
            with run.world.blocks._track_navigation_terrain(reads):
                for x in range(min(source[0], destination[0]) - 1, max(source[0], destination[0]) + 2):
                    for z in range(min(source[2], destination[2]) - 1, max(source[2], destination[2]) + 2):
                        for y in range(destination[1] - 1, source[1] + 3):
                            run.world.blocks.observed_block((x, y, z))
                            run.world.blocks.observed_block((x, y, z), layer=1)
            return reads

        stamp = walk_failure_stamp(run.actor, run.world, run.world.graph, pose)
        cycle = self.record((source, destination), stamp, read_terrain)
        if cycle is not None:
            def current():
                actual_pose = run.actor._unreported_ground_pose(run.world.blocks)
                return actual_pose == pose and self.motion_current(
                    cycle, route_capabilities(run.actor, run.world), actual_pose)
            return current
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
