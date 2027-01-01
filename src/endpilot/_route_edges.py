"""Live route-edge validation; independent of the transport and planner queues."""

from __future__ import annotations

from dataclasses import dataclass

from ._route_state import RouteCursor, InputState, RouteWorld
from ._navigation_attempt import NavigationBudget
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    import asyncio
    from .movement import Movement
from ._route_footing import SurfaceChecks
from .navigation import FootGoal, NearXZGoal
from .simulation import PlayerSimulationState, _OrdinaryEdge, _ordinary_launch_pose, _ordinary_step_edge


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteEdges:
    actor: Movement
    world: RouteWorld
    controls: InputState
    cursor: RouteCursor
    budget: NavigationBudget
    timeout: asyncio.Timeout
    surfaces: SurfaceChecks

    def handoff_open(self, handoff):
        source, destination = handoff.stance, handoff.next_cell
        dx, dz = destination[0] - source[0], destination[2] - source[2]
        dx, dz = (dx > 0) - (dx < 0), (dz > 0) - (dz < 0)
        ascent_start = self.actor._navigation_ascent_start(
            self.world.graph.ascent_jump_boost
        )
        return self.world.graph._window_handoff_open(
            source, destination, dx, dz, ascent_start=ascent_start
        )

    def allows_parkour(self):
        if not self.world.graph.allow_parkour:
            return False
        plan = self.cursor.plan
        if plan is None or not plan.edits:
            return True
        # ActiveRoute bounds this phase at the first action stance. A
        # passage may come first. Neither action has been applied yet.
        return (plan.status == "found" and not self.cursor.handoffs
                and (self.cursor.action == plan.edits[0]
                     or bool(plan.passages) and self.cursor.action == plan.passages[0]))

    def supported_step(self, source, landing, *, axial=False):
        """Bind a released departure and its trajectory to one fresh terrain read set."""
        blocks = self.world.blocks
        reads = blocks.terrain_proof()
        with blocks._track_navigation_terrain(reads):
            departure = self._supported_step_departure(source, landing)
            if departure is None:
                return None, None, reads
            if not axial:
                edge = self.world.graph.ordinary_edge(source, landing, start=departure, supported_launch=True)
            else:
                # The neutral frame can change support or friction on either bank.
                if self.world.graph.edge(source, landing, allow_ordinary=False) is not True:
                    return departure, None, reads
                ice = blocks.terrain.ice_descent(source, landing)
                launch = _ordinary_launch_pose(blocks, source, departure, allow_ice=ice)
                if not isinstance(launch, PlayerSimulationState):
                    return departure, None, reads
                edge = _ordinary_step_edge(blocks, landing, "drop", launch, axial_source=source, allow_ice=ice)
        return departure, edge, reads

    def _supported_step_departure(self, source, landing):
        """Bind the released local stance to this ordinary drop or gap."""
        start = self.actor._navigation_supported_step_start(
            self.world.blocks, source, landing
        )
        if self.controls.release_input or start is None:
            return None
        stamp = (
            self.actor._unreported_ground_pose(self.world.blocks),
            self.actor._dimension_epoch,
            self.actor._positions.origin_revision,
            self.world.blocks._navigation_revision,
        )

        def current():
            if self.controls.release_input or stamp != (
                self.actor._unreported_ground_pose(self.world.blocks),
                self.actor._dimension_epoch,
                self.actor._positions.origin_revision,
                self.world.blocks._navigation_revision,
            ):
                return None
            actual = self.actor._navigation_supported_step_start(
                self.world.blocks, source, landing
            )
            return start if actual == start else None

        return current

    def traverses(self, source, destination):
        if (
            not self.world.graph.uses_traversal(source, destination)
            or self.world.graph.is_door(source)
            or self.world.graph.is_door(destination)
            or any(
                plate in (source, destination)
                for plate, _ in self.world.rules.pressure_passages
            )
        ):
            return False
        if self.actor._foot_cell(self.actor.input_position) != source:
            return self.world.graph.traversal_edge(source, destination) is True
        height = self.surfaces.tread_contact(traversal=True)
        if height is None or height is False:
            return False
        x, _, z = self.actor.input_position
        return (
            self.world.graph.traversal_edge(source, destination, feet=(x, height, z))
            is True
        )

    def contact_descent(self, source, destination):
        """A settled contact can repeat a fresh entry's one-step downhill jump."""
        if (source[1] - destination[1] != 1
                or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1
                or self.controls.release_input or self.controls.release_sneak
                or not self.cursor.movement_only or self.cursor.terrain_prefix
                or (self.cursor.handoffs and not self.cursor.active.candidate.current_detour_segment)
                or not self.cursor.current_goal.fixed_walk_goal()):
            return None
        graph = self.world.graph
        contact = self.actor._idle_motion.contact_at(self.world.blocks, source[1])
        if contact is None or not self.surfaces.reached_cell(source, contact.position[0], contact.position[2]):
            return None
        # Keep graph bounds and step permissions. An entry trajectory on
        # its own proves only physical feasibility from the actual pose.
        start = self.actor._navigation_ordinary_start(self.world.blocks, idle_contact=True)
        if not isinstance(start, tuple) or graph.edge(source, destination, ordinary_start=start) is not True:
            return None
        motion = self.actor._navigation_entry_motion(graph, contact.position, source, destination)
        return motion if isinstance(motion, _OrdinaryEdge) and motion.kind == "jump" else None

    def walks(self, source, destination, *, live_departure=False):
        if source == destination and self.world.graph.is_door(source):
            return self.world.graph.walk_stance(source)
        traversal = self.world.graph.uses_traversal(source, destination)
        if (
            traversal or self.world.graph.uses_tread(source, destination)
        ) and self.actor._foot_cell(self.actor.input_position) == source:
            height = self.surfaces.tread_contact(traversal=traversal)
            if height is not None and height is not False:
                x, _, z = self.actor.input_position
                return self.world.graph.edge(
                    source, destination, tread_origin=(x, height, z)
                )
        if (
            self.world.graph.ascent_jump_boost
            and destination[1] > source[1]
            and self.actor._foot_cell(self.actor.input_position) == source
        ):
            return self.world.graph.edge(
                source,
                destination,
                ascent_start=self.actor._navigation_ascent_start(
                    self.world.graph.ascent_jump_boost
                ),
            )
        # A two-column descent can also describe dry stairs. Revalidate
        # the actual final wet edge without enabling any earlier stops.
        plan = self.cursor.plan
        shallow = (self.world.graph.allow_water and destination[1] == source[1] - 1
                   and plan is not None and (plan.status == "found" or plan.shelf_exit is not None)
                   and isinstance(plan.goal, (FootGoal, NearXZGoal))
                   and plan.nodes[-2:] == (source, destination)
                   and self.world.blocks.terrain.still_water(destination) is True)
        ordinary = self.world.graph.edge(
            source,
            destination,
            ordinary_start=self.world.ordinary_departure if live_departure else None,
            allow_parkour=self.allows_parkour(),
            shallow_arrival=shallow,
        )
        if ordinary is not True and live_departure and self.contact_descent(source, destination) is not None:
            return True
        if ordinary is None and live_departure:
            # Revalidate the live dry launch instead of using the old spawn
            # report or the fictional centered start used for future edges.
            launch = self.actor._navigation_supported_step_start(
                self.world.blocks, source, destination
            )
            if self.world.graph.supported_step_candidate(source, destination, launch):
                return True
        if ordinary is not True and self.parkour_chain(source, destination) is not None:
            return True
        return ordinary

    def expired(self):
        return self.timeout.expired() or self.budget.expired()

    def parkour_chain(self, source, destination):
        if (
            not self.allows_parkour()
            or source[1] != destination[1]
            or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) <= 1
        ):
            return None
        return self.world.graph.parkour_chains(
            source, self.expired, adaptive=False, destination=destination
        ).get(destination) or self.world.graph.parkour_chains(
            source, self.expired, destination=destination
        ).get(destination)
