"""Navigation Footing within one Movement input owner."""

from ._movement_intent import FrameIntent, MotionOverride
import asyncio
import math
from contextlib import nullcontext
from functools import partial
from typing import Literal

from ._route_motion import (
    _PredictedDescent,
    _walking_footprint,
)
from .block_raycast import _float32
from .navigation import Cell, Point
from ._navigation_goals import _is_gap_jump
from ._navigation_graph import _StandingGraph
from .simulation import (
    _POSE_TOLERANCE,
    _REST_SPEED,
    PlayerSimulationState,
    _is_diagonal_rise, _is_dry_ledge_drop,
    _ordinary_launch_pose,
    _ordinary_step_edge,
    _OrdinaryEdge,
)
from .stair_motion import Surface, tread_direct


class NavigationFooting:
    @staticmethod
    def _foot_cell(position: tuple[float, float, float]) -> Cell:
        x, y, z = position
        # Keep a half-block surface in the same cell through float32 position corrections.
        return math.floor(x), round(round(y - 1.62, 4)), math.floor(z)

    def _at_standing_height(self, feet_y: float, *, tolerance: float = 0.05) -> bool:
        return (self._motion.jump.floor is None
                and (self._reports.server_grounding is None or self._reports.server_grounding[1])
                and abs(self._positions.input_origin[1] - (feet_y + 1.62)) <= tolerance)

    def _current_descent(self) -> _PredictedDescent | None:
        descent = self._motion.predicted_descent
        if descent is None:
            return None
        if not descent.landed and self._motion.pending_landing is not descent.landing:
            if self._motion.landing_candidate is not descent.landing:
                self._motion.predicted_descent = None
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if (descent.blocks.dimension_id != descent.dimension or self._ordinary_prediction_pose() != descent.pose
                or self._reports.teleport_pending is not None or self._motion.jump.floor is not None
                or self._incompatible_pose() or self._gliding_or_crawling() or self._swimming
                or self._sneaking or self._actor_flag(flags.SNEAKING) or self._sprint_key or self._sprinting
                or (self._gap_jump_allowed is not None and not self._gap_jump_allowed())):
            self._motion.predicted_descent = None
            return None

        report = self._reports.server_grounding
        if report is not None and report is not descent.correction and report[0] >= descent.landing[0]:
            _, on_ground, position, velocity = report
            eye_y = descent.eye_y
            if (position is not self._positions.input_origin or descent.landed
                    or not all(map(math.isfinite, (*position, *velocity)))
                    or (not on_ground and velocity[1] > 0)):
                self._motion.predicted_descent = None
                return None
            x, y, z = position
            footprint = {(a, b) for a, _, b in _walking_footprint(int(descent.landing[1]), x, z)}
            upper = descent.source_column
            if (descent.position is None and abs(y - (eye_y + 1)) <= .05
                    and upper in footprint and footprint <= descent.landing[2] | {upper}):
                # Further reports can still establish a fall after the body clears this lip.
                descent.correction = report
                return descent
            # Compare with the encoded floor as well as the simulation plane.
            if (on_ground or not max(eye_y, _float32(eye_y)) < y <= _float32(eye_y + 1)
                    or not footprint.issubset(descent.landing[2])):
                self._motion.predicted_descent = None
                return None
            descent.correction, descent.position, descent.fall_speed = report, position, velocity[1]

        if descent.position is not None and descent.position is not self._positions.input_origin:
            self._motion.predicted_descent = None
            return None
        return descent

    def _descent_has_footing(self, blocks, level: int) -> bool:
        descent = self._current_descent()
        if descent is None or not descent.landed or descent.blocks is not blocks or descent.landing[1] != level:
            return False
        if descent.supports(descent.position):
            return True
        self._motion.predicted_descent = None
        return False

    def _walking_height(self, blocks, cell: Cell, grass_path_walking) -> bool:
        if grass_path_walking and blocks.terrain.dry_grass_path_stance(cell) is True:
            # Stock BDS reports either grounded Y on a dry path. Do not modify
            # the input origin or accept this lower height on ordinary blocks.
            return (grass_path_walking() and self._reports.observed_ground is True
                    and (self._at_standing_height(cell[1], tolerance=0.001)
                         or self._at_standing_height(cell[1] - 1 / 16, tolerance=0.001)))
        return self._at_standing_height(cell[1])

    def _navigation_start_is_standing(self, blocks, cell: Cell, grass_path_walking=None, *, carpet=False) -> bool:
        if grass_path_walking is not None and not carpet and self._descent_has_footing(blocks, cell[1]):
            return True
        if carpet:
            if (blocks.terrain.carpet_walk_stance(cell) is not True or self._reports.observed_ground is not True
                    or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
                return False
        elif not self._walking_height(blocks, cell, grass_path_walking):
            return False
        if self._motion.pending_landing is None:
            return True
        ground_tick = self._reports.ground_correction_tick
        return (ground_tick is not None and ground_tick >= self._motion.pending_landing[0]
                and self._positions.input_origin == self.position
                and blocks.terrain.flat_stance(cell, allow_vegetation=True) is True)

    def _carpet_overlap(self, graph: _StandingGraph, cell: Cell, *, predicted=False) -> tuple[Cell, Cell] | None:
        blocks = graph.blocks
        if (not graph.carpet_walking or not (self._reports.observed_ground is True or predicted)
                or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)
                or not self._standard_ground_motion(blocks)):
            return None
        x, _, z = self._positions.input_origin
        neighbors = _walking_footprint(cell[1], x, z) - {cell}
        if len(neighbors) != 1:
            return None
        neighbor, = neighbors
        if ((blocks.terrain.walking_carpet(cell) or blocks.terrain.walking_carpet(neighbor))
                and not (graph.is_door(cell) or graph.is_door(neighbor)) and graph.edge(cell, neighbor) is True):
            return cell, neighbor
        return None

    def _supported_pressure_carpet_start(self, graph, cell):
        blocks = graph.blocks
        if (not graph.carpet_walking or not graph.pressure_approach(cell) or not blocks.terrain.walking_carpet(cell)
                or self._positions.input_origin != self.position or max(map(abs, self._motion.velocity)) >= _REST_SPEED
                or self._unreported_ground_pose(blocks) is None
                or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
            return False
        x, eye, z = self._positions.input_origin
        feet = (x, eye - 1.62, z)
        return blocks.terrain.level_walk_clearance(feet, feet) is True

    def _wading_origin(self, graph, cell):
        if not graph.wading_start(cell):
            return False
        x, _, z = self._positions.input_origin
        return (self._standard_ground_motion(graph.blocks) and self._swimming is False
                and (self._positions.input_origin == self.position or self._motion.shallow_rest == (
                    self._positions.sequence, self._positions.origin_revision, self._reports.pose_generation))
                and self._reports.observed_ground is not False and self._reports.teleport_pending is None
                and self._positions.sequence != self._reports.external_motion_position_sequence
                and self._motion.pending_landing is None and not self._motion.jump_was_pressed
                and self._motion.jump.floor is None and self._motion.fall_velocity is None
                and self._motion.unconfirmed_ground_release_tick is None
                and self._at_standing_height(cell[1], tolerance=.001)
                and self._wet_bed_contact(graph, cell, x, z))

    def _wet_bed_contact(self, graph, cell, x, z):
        footprint = _walking_footprint(cell[1], x, z)
        if footprint == {cell} and max(map(abs, self._motion.velocity)) < _REST_SPEED:
            return True
        # Both respawn and grounded corrections can round a 2259
        # bank contact slightly inside its face. Only a grounded
        # correction can additionally retain one tick of liquid gravity.
        if graph.blocks._protocol != 2259 or max(map(abs, self._motion.velocity[::2])) >= _REST_SPEED:
            return False
        report = self._reports.server_grounding
        if report is None:
            pose = self.position_observation
            if (pose is None or pose.source != "Respawn" or pose.position is not self.position
                    or abs(self._motion.velocity[1]) >= _REST_SPEED):
                return False
        elif not report[1] or report[2] is not self.position or not -.005 <= report[3][1] <= 0:
            return False
        elif footprint == {cell}:
            return True
        i, y, k = cell
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            distance = (x - i - .5) * dx + (z - k - .5) * dz
            if (abs(distance - .2) <= _POSE_TOLERANCE and footprint <= {cell, (i + dx, y, k + dz)}
                    and graph._water_shore(cell, (i + dx, y + 1, k + dz), 1)):
                return True
        return False

    def _navigation_start_status(self, graph: _StandingGraph, cell: Cell) -> Literal["unknown", "unreachable"] | None:
        if (self._motion.unconfirmed_ground_release_tick is not None
                or (graph.allow_water and self._positions.sequence == self._reports.external_motion_position_sequence)):
            return "unknown"
        if graph.rules.step_regions:
            if self._positions.input_origin is None:
                return "unknown"
            x, eye_y, z = self._positions.input_origin
            if not graph.rules._region_entry((x, eye_y - 1.62, z), cell):
                return "unreachable"
        blocks = graph.blocks
        if graph.grass_path_walking is not None and self._navigation_grounded_move(blocks):
            return None
        if graph.wading_start(cell):
            return None if self._wading_origin(graph, cell) else "unknown"
        carpet = graph.carpet_walking and blocks.terrain.walking_carpet(cell)
        if carpet and blocks.terrain.carpet_walk_stance(cell) is None:
            return "unknown"
        traversal = self._navigation_traversal_pose(graph, cell)
        if traversal or graph.tread_kind(cell) is not None or self._navigation_offset_tread(graph, cell):
            footing = self._navigation_tread_footing(graph, traversal=traversal)
            return "unknown" if footing is None else "unreachable" if footing is False else None
        grass_path_walking = graph.grass_path_walking
        if grass_path_walking is not None and not carpet and self._idle_motion.contact_at(blocks, cell[1]) is not None:
            return None
        if (self._navigation_start_is_standing(blocks, cell, grass_path_walking, carpet=carpet)
                or carpet and self._supported_pressure_carpet_start(graph, cell)):
            return None
        if self._motion.pending_landing is None and self._carpet_overlap(graph, cell) is not None:
            return None
        if (graph.carpet_walking and self._reports.observed_ground is True
                and self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
            x, _, z = self._positions.input_origin
            for support in _walking_footprint(cell[1], x, z):
                block = blocks.observed_block(support)
                if (block is None or block.is_air is None or blocks.terrain.walking_carpet(support)
                        and blocks.terrain.carpet_walk_stance(support) is None):
                    return "unknown"
        if (grass_path_walking is not None and grass_path_walking()
                and self._at_standing_height(cell[1] - 1 / 16, tolerance=.001)):
            if self._idle_motion.unreported_standing(blocks, None):
                return self._lowered_path_support(graph, cell)
            if blocks.terrain.dry_grass_path_stance(cell) is None:
                return "unknown"
        return "unreachable"

    def _lowered_path_support(self, graph, cell):
        """Check the entire footprint at a known lowered path height."""
        x, eye, z = self._positions.input_origin
        feet = x, eye - 1.62, z
        footprint = _walking_footprint(cell[1], x, z)
        terrain = graph.blocks.terrain
        if not all(map(graph.in_bounds, footprint)):
            return "unknown" if terrain.dry_grass_path_stance(cell) is None else "unreachable"
        evidence = (*map(terrain.dry_grass_path_stance, footprint), terrain.level_walk_clearance(feet, feet))
        if False in evidence:
            return "unreachable"
        return None if all(evidence) else "unknown"

    def _navigation_edge_pose(self, level: int, blocks=None) -> bool:
        if blocks is not None and self._idle_motion.contact_at(blocks, level) is not None:
            return True
        return (self._reports.observed_ground is not False
                and self._motion.pending_landing is None and self._motion.fall_velocity is None
                and not (self._incompatible_pose() or self._gliding_or_crawling() or self._swimming)
                and self._at_standing_height(level, tolerance=_POSE_TOLERANCE))

    def _navigation_shore_pose(self, blocks, level: int):
        if (self._reports.observed_ground is not True or self._reports.teleport_pending is not None
                or self._positions.sequence == self._reports.external_motion_position_sequence
                or self._motion.jump_was_pressed or self._motion.jump.floor is not None
                or not self._navigation_edge_pose(level) or not self._standard_ground_motion(blocks)):
            return None
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            return pose, self._reports.pose_generation, self._positions.sequence, self._reports.correction_count

    def _navigation_walk_stance(self, graph: _StandingGraph, cell: Cell) -> tuple[bool | None, bool]:
        if graph.wading_start(cell):
            return self._wading_origin(graph, cell), False
        traversal = self._navigation_traversal_pose(graph, cell)
        offset_tread = self._navigation_offset_tread(graph, cell)
        if traversal or offset_tread:
            footing = self._navigation_tread_footing(graph, traversal=traversal)
            return (None if footing is None else footing is not False), offset_tread
        stance = graph.walk_stance(cell)
        x, y, z = self._positions.input_origin
        feet = (x, y - 1.62, z)
        if graph.grass_path_walking is not None and graph.blocks.terrain.overhangs_water(feet):
            shore_pose = self._navigation_shore_pose(graph.blocks, cell[1])
            return (False if shore_pose is None else graph.blocks.terrain.level_walk_clearance(feet, feet, shore=True)), True
        if graph.grass_path_walking is not None and self._idle_motion.contact_at(graph.blocks, cell[1]) is not None:
            return True, stance is not True or math.hypot(cell[0] + .5 - x, cell[2] + .5 - z) > .12
        if stance is True or graph.grass_path_walking is None or not self._navigation_edge_pose(cell[1]):
            return stance, False
        if len(_walking_footprint(cell[1], x, z)) == 1:
            return stance, False
        return graph.blocks.terrain.level_walk_clearance(feet, feet), True

    @staticmethod
    def _navigation_entry_path(blocks, origin: Point, destination: Cell, *, shore=False) -> tuple[Point, ...] | Literal[False] | None:
        x, level, z = destination
        feet = (origin[0], origin[1] - 1.62, origin[2])
        stance = blocks.terrain.flat_stance(destination, allow_vegetation=True)
        if stance is False or abs(feet[1] - level) > _POSE_TOLERANCE:
            return False
        if stance is None:
            return None
        target = (x + .5, feet[1], z + .5)
        tracking = blocks._missing_sections is not None
        unknown = False

        def clear(start, end):
            nonlocal unknown
            with blocks._track_missing_sections() if tracking else nullcontext(()) as missing:
                status = blocks.terrain.level_walk_clearance(start, end, shore=shore)
            if tracking and status is None:
                blocks._record_missing_sections(missing)
            unknown |= status is None
            return status

        if shore and (dry_target := blocks.terrain.level_walk_clearance(target, target)) is not True:
            return dry_target
        if clear(feet, target) is True:
            return (target,)

        def via(axis, coordinate):
            aligned = (coordinate, feet[1], feet[2]) if axis == 0 else (feet[0], feet[1], coordinate)
            if aligned == feet or clear(feet, aligned) is not True:
                return None
            # Establish a dry footprint before changing direction. A turn
            # still over the water would depend on canceling lateral drift.
            if shore and blocks.terrain.overhangs_water(aligned):
                return None
            if clear(aligned, target) is True:
                return aligned, target
            # Cross at the aligned coordinate, then finish centering within the destination.
            crossed = (coordinate, feet[1], target[2]) if axis == 0 else (target[0], feet[1], coordinate)
            if crossed != aligned and clear(aligned, crossed) is True and clear(crossed, target) is True:
                return aligned, crossed, target
            return None

        axes = sorted((0, 2), key=lambda axis: -abs(feet[axis] - target[axis])) if shore else (0, 2)
        for axis in axes:
            if shore or math.floor(target[axis]) == math.floor(feet[axis]):
                if (path := via(axis, target[axis])) is not None:
                    return path
        if shore:
            return None if unknown else False
        # Offset sampling proposes sweeps. Only unresolved sweeps establish terrain dependencies.
        with blocks._track_missing_sections() if tracking else nullcontext():
            candidates = blocks.terrain.level_walk_alignment_offsets(feet, target)
        for axis, offsets in zip((0, 2), candidates):
            for coordinate in offsets:
                if (path := via(axis, coordinate)) is not None:
                    return path
        # The sampled alignments do not exhaust the continuous walkable region.
        return None

    def _navigation_ordinary_start(
        self, blocks, *, idle_contact=False,
    ) -> tuple[Point, tuple[float, float]] | Literal[False] | None:
        """Preserve unknown contact and reuse only a still-current committed landing."""
        if self._reports.teleport_pending is not None:
            return None
        if idle_contact and self._idle_motion.contact_at(blocks) is not None and max(map(abs, self._motion.velocity)) < _REST_SPEED:
            x, y, z = self._positions.input_origin
            return (x, y - 1.62, z), (self._motion.velocity[0], self._motion.velocity[2])
        if (self._motion.pending_landing is not None or self._motion.jump.floor is not None or self._motion.fall_velocity is not None
                or self._motion.jump_was_pressed):
            return False
        x, y, z = self._positions.input_origin
        if self._reports.observed_ground is not True and not self._descent_has_footing(blocks, self._foot_cell((x, y, z))[1]):
            return self._reports.observed_ground
        return (x, y - 1.62, z), (self._motion.velocity[0], self._motion.velocity[2])

    def _navigation_supported_step_start(self, blocks, source, destination, *, read_only=False):
        """Read a local dry launch. Execution always requires the live owner."""
        if ((not read_only and (self._active_done is None or not self._action_lock.locked()))
                or self._stop_requested or self._reports.observed_ground is not None
                or not (_is_gap_jump(source, destination)
                        or (source[1] - destination[1] == 1 or _is_dry_ledge_drop(source, destination))
                        and max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) == 1)
                or self._positions.input_origin is None or self._foot_cell(self._positions.input_origin) != source
                or max(map(abs, self._motion.velocity)) >= _REST_SPEED
                or self._motion.velocity[1] != 0.):
            return None
        owner = "observer" if read_only else "navigation"
        if self._at_standing_height(source[1], tolerance=.001):
            witness = self._supported_stationary_input(blocks, owner=owner)
            if witness is None:
                return None
            return witness[2], (self._motion.velocity[0], self._motion.velocity[2])

        # The graph models a dry path at 15/16. Only a stationary axial
        # step down may launch from that plane, using its actual eye pose.
        if (source[1] - destination[1] != 1
                or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1
                or any(self._motion.velocity)
                or not self._at_standing_height(source[1] - 1 / 16, tolerance=.001)
                or not self._idle_motion.unreported_standing(blocks, None)
                or blocks.terrain.dry_grass_path_stance(source) is not True):
            return None
        witness = self._stopped_input_pose(blocks, owner=owner)
        if witness is None:
            return None
        feet = witness[2]
        if (math.hypot(feet[0] - source[0] - .5, feet[2] - source[2] - .5) > .12
                or blocks.terrain.level_walk_clearance(feet, feet) is not True):
            return None
        return feet, (0., 0.)

    @staticmethod
    def _adjacent_contact_jump(source: Cell, destination: Cell) -> bool:
        return (destination[1] - source[1] in (0, -1)
                and max(abs(destination[0] - source[0]), abs(destination[2] - source[2])) == 1)

    def _navigation_supported_ascent_start(self, blocks, source, destination):
        """Current owned support, not a newly reported server ground bit."""
        if (self._reports.observed_ground is not None or self._positions.input_origin is None
                or self._foot_cell(self._positions.input_origin) != source
                or destination[1] - source[1] != 1
                or max(abs(destination[0] - source[0]), abs(destination[2] - source[2])) != 1
                or self._motion.velocity != (0., 0., 0.)):
            return None
        witness = self._supported_stationary_input(
            blocks, owner="navigation")
        if witness is None:
            return None
        return witness[2], (0., 0.)

    def _proved_ascent_edge(self, graph, source: Cell, destination: Cell, *, supported_ascent=False):
        """Prove one ordinary adjacent rise from supported dry settled feet."""
        diagonal = _is_diagonal_rise(source, destination)
        blocks = graph.blocks
        contact = self._idle_motion.contact_at(blocks, source[1])
        position = self._positions.input_origin
        if (position is None or self._foot_cell(position) != source
                or (contact is None and not supported_ascent and (self._reports.observed_ground is not True
                                         or self._motion.unconfirmed_ground_release_tick is not None
                                         or self._positions.sequence == self._reports.external_motion_position_sequence
                                         or self._ordinary_prediction_pose() is None
                                         or not self._ray_pose_current))
                or not self._standard_ground_motion(blocks)
                or destination[1] - source[1] != 1
                or max(abs(destination[0] - source[0]), abs(destination[2] - source[2])) != 1
                or max(map(abs, self._motion.velocity)) >= _REST_SPEED
                or graph.uses_tread(source, destination) or graph.is_door(destination)
                or self._navigation_ascent_boost(blocks) != 0
                or diagonal and any(self._motion.velocity)
                or graph.edge(source, destination, allow_ordinary=diagonal) is not True):
            return False
        x, _, z = position
        if (math.hypot(x - source[0] - .5, z - source[2] - .5) > .12
                or not all(blocks._dry_full_support((cell[0], cell[1] - 1, cell[2]),
                                                    ordinary_friction=True) is True
                           for cell in (source, destination))):
            return False
        # The contact is a committed local collision witness, not a fresh server
        # ground report. Cross ordinary rechecks this proof and each simulated
        # step before transport submission, and handles uncertain release.
        departure = (partial(self._navigation_supported_ascent_start, blocks, source, destination)
                     if supported_ascent else
                     partial(self._navigation_ordinary_start, blocks, idle_contact=contact is not None))
        launch = _ordinary_launch_pose(blocks, source, departure)
        if not isinstance(launch, PlayerSimulationState):
            return launch
        return _ordinary_step_edge(blocks, destination, "jump", launch, contact_ascent=True,
                                   immediate_jump=supported_ascent or diagonal)

    def _navigation_entry_motion(self, graph, origin: Point, source: Cell, destination: Cell):
        blocks = graph.blocks
        shore = blocks.terrain.overhangs_water((origin[0], origin[1] - 1.62, origin[2]))
        if shore and (source[1] != destination[1] or self._navigation_shore_pose(blocks, source[1]) is None):
            return False
        path = self._navigation_entry_path(blocks, origin, destination, shore=shore)
        if isinstance(path, tuple) and max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) == 1:
            return _OrdinaryEdge("walk", path=path)
        if shore:
            return None if path is None else False
        contact = self._idle_motion.contact_at(blocks, source[1])
        if contact is not None and destination[1] - source[1] == 1:
            transition = self._proved_ascent_edge(graph, source, destination)
        elif contact is None:
            transition = graph.ordinary_edge(source, destination, start=partial(self._navigation_ordinary_start, blocks))
        elif (not graph.allow_gap or not self._adjacent_contact_jump(source, destination)
              or (source[1] != destination[1] and not (graph.allow_short_descent and graph.allow_vertical))
              or graph.uses_tread(source, destination) or graph.is_door(destination)):
            transition = False
        else:
            stance = graph._level_stance(destination)
            launch = _ordinary_launch_pose(blocks, source, partial(self._navigation_ordinary_start, blocks, idle_contact=True))
            if stance is False or launch is False:
                transition = False
            elif stance is None or launch is None:
                transition = None
            else:
                transition = _ordinary_step_edge(blocks, destination, "jump", launch)
        return None if path is None and transition is False else transition

    def _navigation_contact_entry(self, graph, cell, goal, edge_pose):
        if edge_pose:
            return True
        if graph.grass_path_walking is None or self._idle_motion.contact_at(graph.blocks, cell[1]) is None:
            return False
        # Keep exact goal matching for a certified origin already over a grid stance.
        return graph.check_goal(goal, cell, eye=self._positions.input_origin,
                                visibility_standing=partial(self._navigation_visibility_standing,
                                                            supported_blocks=graph.blocks))[0] is not True

    def _navigation_entry_edge(
        self, graph, origin: Point, source: Cell, destination: Cell, *, offset_tread=False,
    ) -> bool | None:
        if offset_tread:
            if self._positions.input_origin != origin or self._idle_motion.contact_at(graph.blocks) is not None:
                return None
            traversal = self._navigation_traversal_pose(graph, source)
            footing = self._navigation_tread_footing(graph, traversal=traversal)
            if footing is None or footing is False:
                return footing
            if source == destination:
                return True
            if (max(abs(source[i] - destination[i]) for i in (0, 2)) != 1
                    or abs(source[1] - destination[1]) > 1
                    or graph.is_door(destination)
                    or any(plate == destination for plate, _ in graph.rules.pressure_passages)):
                return False
            feet = origin[0], footing, origin[2]
            if traversal:
                return graph.traversal_edge(source, destination, feet=feet)
            return tread_direct(graph.blocks, feet, destination, axis_orders=True)
        if destination == source:
            # The graph's initial node names the mover's actual pose here.
            feet = (origin[0], origin[1] - 1.62, origin[2])
            shore = graph.blocks.terrain.overhangs_water(feet)
            if shore and self._navigation_shore_pose(graph.blocks, source[1]) is None:
                return False
            return graph.blocks.terrain.level_walk_clearance(feet, feet, shore=shore)
        motion = self._navigation_entry_motion(graph, origin, source, destination)
        return True if isinstance(motion, _OrdinaryEdge) else motion

    def _unreported_ground_pose(self, blocks):
        if (self._reports.observed_ground is not None or self._positions.input_origin is None or not self._can_send_input
                or not self._prediction_enabled or not self._ray_pose_current or self._reports.teleport_pending is not None
                or self._motion.jump.floor is not None or self._motion.jump_was_pressed or self._motion.pending_landing is not None
                or self._motion.fall_velocity is not None or self._motion.unconfirmed_ground_release_tick is not None
                or self._positions.sequence == self._reports.external_motion_position_sequence
                or self._prediction_flying is not None and self._prediction_flying()
                or self._swimming or self._incompatible_pose() or not self._ordinary_ground_controls(blocks)
                or not all(map(math.isfinite, (*self._positions.input_origin, *self._motion.velocity, self._movement_speed)))):
            return None
        return self._reports.pose_generation, self._reports.prediction_pose_revision, self._positions.sequence, self._reports.correction_count

    def _settled_unreported_ground_origin(self) -> bool:
        observation = self.position_observation
        return (self._positions.input_origin == self.position and max(map(abs, self._motion.velocity)) < _REST_SPEED
                # With unreported grounding, MovePlayer can only be an acknowledged teleport.
                and (observation is None or observation.source in ("Respawn", "MovePlayer")))

    def _settled_unreported_descent_origin(self, blocks, source: Cell) -> bool:
        """Prove an accepted stationary origin without inventing a ground report."""
        if (self._stop_requested or self._unreported_ground_pose(blocks) is None
                or not self._settled_unreported_ground_origin()):
            return False
        x, y, z = self._positions.input_origin
        feet = x, y - 1.62, z
        return (math.hypot(x - source[0] - .5, z - source[2] - .5) <= .12
                and _walking_footprint(source[1], x, z).issubset({source})
                and self._at_standing_height(source[1], tolerance=.001)
                and blocks.terrain.level_walk_clearance(feet, feet) is True)

    def _navigation_fractional_stop(self, graph, cell):
        """Require fresh support under a stationary, unreported release."""
        if self._at_standing_height(cell[1] - 1 / 16, tolerance=.001):
            return self._lowered_path_support(graph, cell) is None
        x, eye, z = self.input_position
        if (eye - 1.62 <= cell[1] or _walking_footprint(cell[1], x, z) != {cell}
                or graph.tread_kind(cell) != "snow"):
            return False
        level = self._navigation_tread_footing(graph, predicted=True)
        return level is not False and level is not None and abs(eye - 1.62 - level) <= .001

    def _navigation_tread_footing(self, graph: _StandingGraph, *, predicted=False, traversal=False):
        if ((self._reports.observed_ground is False or self._motion.fall_velocity is not None)
                and self._idle_motion.contact_at(graph.blocks) is None):
            return False
        if (self._motion.jump.floor is not None or self._motion.pending_landing is not None
                or not self._standard_ground_motion(graph.blocks)):
            return False
        if self._reports.observed_ground is None and (self._unreported_ground_pose(graph.blocks) is None
                or not predicted and not self._idle_motion.unreported_standing(graph.blocks, None)):
            return False
        x, eye_y, z = self._positions.input_origin
        feet = x, eye_y - 1.62, z
        if traversal:
            if self._positions.sequence == self._reports.external_motion_position_sequence:
                return False
            return Surface.TRAVERSAL.footing(graph.blocks, feet)
        level = Surface.TREAD.footing(graph.blocks, feet)
        if self._reports.observed_ground is None and level is not False and level is not None:
            feet = (x, level, z)
            contact = graph.blocks.terrain.level_walk_clearance(feet, feet)
            if contact is not True:
                return contact
        return level

    def _navigation_traversal_pose(self, graph: _StandingGraph, cell: Cell) -> bool:
        if not graph._fractional_feet:
            return False
        x, eye_y, z = self._positions.input_origin
        return graph.traversal_pose(cell, (x, eye_y - 1.62, z))

    def _navigation_offset_tread(self, graph: _StandingGraph, cell: Cell) -> bool:
        x, eye, z = self._positions.input_origin
        feet_y = eye - 1.62
        blocks = graph.blocks
        if (abs(feet_y - cell[1]) <= _POSE_TOLERANCE or not graph._fractional_feet
                or self._idle_motion.contact_at(blocks) is not None or graph.tread_kind(cell) is not None
                or graph.traversal_cell(cell) or (graph.carpet_walking and blocks.terrain.walking_carpet(cell))
                or blocks.terrain.dry_grass_path_stance(cell) is True):
            return False
        if graph.traversal_pose(cell, (x, feet_y, z)):
            return True
        # Missing primary geometry at the fractional contact still needs a footing check.
        return any(
            other != cell and (graph.tread_kind(other) is not None
                               or blocks.air((other[0], math.floor(feet_y), other[2])) is None)
            for other in _walking_footprint(cell[1], x, z)
        )

    def _grounded_move_pose(self) -> bool:
        return (self._ordinary_prediction_pose() is not None
                and not (self._incompatible_pose() or self._gliding_or_crawling() or self._swimming))

    def _navigation_grounded_move(self, blocks) -> bool:
        report = self._reports.ground_move
        grounding = self._reports.server_grounding
        if (report is None or not report.fall_landing or blocks._closed or report.observation is not self._positions.observation
                or self._positions.input_origin != report.observation.position or self._reports.observed_ground is not True
                or grounding is None or grounding[1] or self._motion.unconfirmed_ground_release_tick is not None
                or not self._grounded_move_pose()):
            return False
        feet = self.observed_feet_position
        return feet is not None and blocks.terrain.level_walk_clearance(feet, feet) is True

    def _rebase_grounded_move(self) -> None:
        # The newer normal MovePlayer pose supersedes the older airborne prediction.
        self._reports.discard_move_landing()
        self._reports.server_grounding = None
        self._finish_jump()
        self._motion.pending_landing = None

    async def _settle_unexpected_walk_correction(self, blocks, *, frames, current, landing, send_hold,
                                                 release_tick=None):
        """Release a plain walk while the server reports an unexpected airborne pose.

        No movement or jump is predicted here. Require a fresh server grounding
        receipt at or after the release, with the ordinary release proof and
        observed terrain clearance, before letting the caller replan.
        """
        if frames <= 0 or not current():
            return None
        # A failed crossing can already have submitted its neutral pair.
        # A delayed correction for that release still belongs to this hold.
        if release_tick is None:
            release_tick = self._tick
        self.defer_ground_release(release_tick)
        for _ in range(frames):
            if not current():
                break
            # Keep the latest accepted pose; this is not a guessed landing.
            await send_hold(FrameIntent(override=MotionOverride(hold_position=True)))
            await asyncio.sleep(.05)
            if not current():
                break
            grounding = self._reports.server_grounding
            if (grounding is not None and grounding[0] >= release_tick and grounding[1]
                    and grounding[2] is self.position is self._positions.input_origin
                    and self._reports.observed_ground is True and self._motion.unconfirmed_ground_release_tick is None
                    and all(map(math.isfinite, (*grounding[2], *grounding[3])))):
                feet = self.observed_feet_position
                if feet is not None and blocks.terrain.level_walk_clearance(feet, feet) is True:
                    return landing(self._foot_cell(self._positions.input_origin))
                return None
        return None

    async def _acquire_recovery_stance(self, blocks, life_epoch: int) -> bool:
        """Acquire the action lock at a standing pose after a routed pickup."""
        after_tick = None
        after_report = None

        def world_is_current():
            if self._closing:
                raise ConnectionError("movement is closed")
            return blocks.life_epoch == life_epoch and not self._changing_dimension

        def landed_by_move():
            report = self._reports.ground_move
            return (after_report is not None and report is not None and report.sequence > after_report
                    and report.after(max(after_tick, self._reports.last_correction_tick))
                    and report.observation.position == self.position and report.grounding is self._reports.server_grounding)

        def ready():
            self._require_ground_input()
            position = self._positions.input_origin
            if (position is None or not self._can_send_input or not self._ray_pose_current
                    or self._reports.observed_ground is False or not all(map(math.isfinite, position))):
                return False
            cell = self._foot_cell(position)
            if blocks.terrain.flat_stance(cell, allow_vegetation=True) is not True:
                return False
            if after_tick is None:
                return self._navigation_start_is_standing(blocks, cell)
            if self.position != position or self.observed_feet_position is None:
                return False
            if landed_by_move():
                return abs(position[1] - (cell[1] + 1.62)) <= 0.05
            # A position-only packet can move the pose onto the floor without
            # establishing that the server says it landed there.
            grounding = self._reports.server_grounding
            return (grounding is not None and grounding[0] > after_tick and grounding[1]
                    and grounding[2] == position and self._navigation_start_is_standing(blocks, cell))

        b = self.packets.protocol.binding

        observed = (
            b.packet_id("CorrectPlayerMovePredictionPacket"), b.MovePlayerPacket.ID,
            b.packet_id("ServerPlayerPostMovePositionPacket"), b.UpdateBlockPacket.ID,
            b.packet_id("UpdateSubChunkBlocksPacket"), b.packet_id("LevelChunkPacket"), b.packet_id("SubChunkPacket"),
            b.SetActorLinkPacket.ID, b.ChangeDimensionPacket.ID, b.RespawnPacket.ID, b.DisconnectPacket.ID,
        )
        while world_is_current():
            if ready():
                await self._action_lock.acquire()
                acquired = False
                try:
                    acquired = world_is_current() and ready()
                    if acquired:
                        if landed_by_move():
                            self._rebase_grounded_move()
                        return True
                finally:
                    if not acquired:
                        self._action_lock.release()
            else:
                if after_tick is None:
                    after_tick = self._reports.last_correction_tick
                    after_report = self._reports.travel_reports
                await self.packets.wait_for_packet(observed, timeout=None,
                                                   match=lambda _: not world_is_current() or ready())
        return False

    def _navigation_visibility_standing(self, *, supported_blocks=None) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        if self._reports.observed_ground is False and (
                supported_blocks is None or not self._idle_motion.settled_contact(supported_blocks)):
            return False
        return not (self._sneaking or self._actor_flag(flags.SNEAKING)
                    or self._swimming or self._incompatible_pose() or self._gliding_or_crawling())
