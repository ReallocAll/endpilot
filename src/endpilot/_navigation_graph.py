"""Standing geometry and allowed edges over observed terrain. Search never commits a move."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import nullcontext
from dataclasses import replace
from fractions import Fraction
from functools import lru_cache
from itertools import pairwise
import math
from typing import Literal
from weakref import ref

from .stair_motion import Surface, _footprint, is_stair_ascent, stair_edge, tread_edge, tread_kind
from .simulation import (
    _is_diagonal_rise, _is_dry_ledge_drop, _runout,
    PlayerSimulationState, _JUMP_BOOST_PER_LEVEL, _JUMP_TAKEOFF_SPEED, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE,
    _OrdinaryEdge, _capture_terrain, _collision_pose, _feet_support, _ordinary_launch_pose, _ordinary_step_edge,
)
from .block_raycast import _UNIT_BOX
from .block_view import BlockView, _terrain_verdict
from ._water_terrain import _OpenWaterShore, _RoofedWaterShore, _WadingShore, _WaterShore
from .passages import _direct_passage_target, _fence_gate, _read_passage

from .navigation import (
    FootGoal, XZGoal, NearXZGoal,
    AllGoal, BlockFaceMatch, Cell, EntityVisibilityGoal, NavigationPlan, NavigationRules, Point, _HORIZONTAL_FACES, _HORIZONTAL_STEPS,
    _LADDER_APPROACH, _LADDER_STRIDE, _PARKOUR_STRIDE, _WATER_SPANS, _finish_navigation_search,
)
from ._navigation_edits import GraphEdits, _EditedBlockView
from ._route_contracts import _NavigationEditResources
from ._navigation_expansion import SearchPass
from ._navigation_search import SearchLaunch, SearchWindow, StandingSearch
from ._navigation_goals import (
    _GoalState, _LadderDescent, _is_gap_jump, _is_ladder_climb, _is_lower_slab_lane,
    _ladder_descent_geometry, _ladder_platform_geometry, _ladder_platform_jump,
    _water_crossing_span,
)
from ._parkour_motion import _ParkourChain, _parkour_lane
from ._parkour_search import ParkourSearch


class _StandingGraph(GraphEdits):
    def __init__(self, blocks, start: Cell, rules: NavigationRules, *, allow_vertical: bool,
                 allow_gap: bool = False, allow_dry_ledge_drop: bool = False, allow_ladder: bool = False,
                 allow_water: bool = False, allow_lower_slab_lane: bool = False,
                 air_supply: Callable[[], int | None] | None = None,
                  allow_short_descent: bool = False, allow_door: bool = False,
                 pickup_descent: bool = False,
                  grass_path_walking: Callable[[], bool] | None = None, carpet_walking: bool = False,
                  ascent_jump_boost: int | None = 0,
                  allow_parkour: bool = False):
        self.blocks = blocks
        self._ladder_scope = None
        self.origin = start
        self._min_y = start[1] - rules.vertical_radius
        self._max_y = start[1] + rules.vertical_radius
        self.rules = rules
        self.allow_vertical = allow_vertical
        self.allow_gap = allow_gap
        self.allow_parkour = allow_parkour and not rules._ordinary_steps_only
        self._parkour_chains = ParkourSearch(blocks) if self.allow_parkour else None
        self.allow_dry_ledge_drop = allow_dry_ledge_drop and not rules._ordinary_steps_only
        self.allow_ladder = allow_ladder and not rules._ordinary_steps_only
        dimension = blocks.dimension_bounds if self.allow_ladder else None
        self._ladder_min_y = self._min_y if dimension is None else max(self._min_y, dimension.min_y)
        self._ladder_max_y = self._max_y if dimension is None else min(self._max_y, dimension.max_y_exclusive - 1)
        self.allow_short_descent = allow_short_descent
        self.pickup_descent = pickup_descent
        self.allow_door = allow_door and not rules._ordinary_steps_only
        self.shared_passages = ()
        self.excluded_pressure_plates = frozenset(plate for plate, door in rules.pressure_passages
                                                   if door in rules.excluded_passages)
        self.allow_water = allow_water and not rules._ordinary_steps_only
        self._air_supply = air_supply
        self._water_entry_filter = None
        self.allow_lower_slab_lane = allow_lower_slab_lane and not rules._ordinary_steps_only
        self.grass_path_walking = grass_path_walking
        self.carpet_walking = carpet_walking
        self.ascent_jump_boost = ascent_jump_boost

    def is_door(self, cell: Cell) -> bool:
        return self.allow_door and self.blocks._door(cell)

    def passage_click_allowed(self, cell: Cell) -> bool:
        return (self.allow_door and cell not in self.rules.excluded_passages and cell not in self.shared_passages
                and (self.rules.allow_open_doors or cell in self.rules.open_passages))

    def possible_passage_click(self, cell: Cell) -> bool:
        if not self.passage_click_allowed(cell):
            return False
        if cell in self.rules.open_passages:
            return True
        target = _direct_passage_target(self.blocks, cell)
        return target is not None and target[0] == cell

    def pressure_passage(self, plate, door):
        if (not self.allow_door or plate in self.excluded_pressure_plates
                or (plate, door) not in self.rules.pressure_passages or plate[1] != door[1]
                or abs(plate[0] - door[0]) + abs(plate[2] - door[2]) != 1):
            return None
        state = _read_passage(self.blocks, door)
        if state is None or len(state.parts) != 2 or plate[state.travel_axis] == door[state.travel_axis]:
            return None
        return state

    def pressure_space(self, plate, door):
        if self.pressure_passage(plate, door) is None:
            return False
        before = tuple(2 * a - b for a, b in zip(plate, door, strict=True))
        beyond = tuple(2 * b - a for a, b in zip(plate, door, strict=True))
        # Both sides must be known. The opposite side clears the door, and
        # the pad side lets a returning player get fully off the plate.
        checks = [self.pressure_stance(plate), self.blocks._door_walk_support(door)]
        checks.extend(self.pressure_runout(cell) for cell in (before, beyond))
        return _terrain_verdict(checks)

    def pressure_runout(self, cell):
        # A stopping cell may be carpeted, but it must stand on its own as
        # ordinary dry terrain, even if an adjacent mechanism is authorized.
        stance = (self.blocks.terrain.carpet_walk_stance(cell)
                  if self.carpet_walking and self.blocks.terrain.walking_carpet(cell)
                  else self.blocks.terrain.flat_stance(cell, allow_vegetation=True))
        support = self.blocks._door_walk_support(cell)
        return _terrain_verdict((stance, support))

    def pressure_approach(self, cell):
        return any(cell == tuple(2 * b - a for a, b in zip(plate, door, strict=True))
                   and self.pressure_passage(plate, door) is not None
                   for plate, door in self.rules.pressure_passages)

    def pressure_stance(self, cell):
        doors = tuple(door for plate, door in self.rules.pressure_passages if plate == cell)
        if not doors:
            return False
        plate = self.blocks._wood_pressure_plate(cell)
        if plate is None or not any(self.pressure_passage(cell, door) for door in doors):
            return False
        x, y, z = cell
        checks = self.blocks._door_walk_support(cell), self.blocks.terrain.stance_clearance((x, y + 1, z))
        return _terrain_verdict(checks)

    @property
    def _fractional_feet(self) -> bool:
        return self.allow_gap and self.allow_vertical and self.grass_path_walking is not None

    def tread_kind(self, cell: Cell) -> str | None:
        if self._fractional_feet:
            return tread_kind(self.blocks, cell)
        return None

    def uses_tread(self, source: Cell, destination: Cell) -> bool:
        if source == destination:
            return self.tread_kind(source) is not None
        return (abs(source[1] - destination[1]) <= 1
                and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) == 1
                and (self.tread_kind(source) is not None or self.tread_kind(destination) is not None))

    def _traversal_shape_cell(self, cell: Cell) -> bool:
        if (not self._fractional_feet or self.is_door(cell)
                or any(plate == cell for plate, _ in self.rules.pressure_passages)):
            return False
        x, y, z = cell
        for position in (cell, (x, y - 1, z)):
            block = self.blocks.observed_block(position)
            if block is not None and block.is_air is not True:
                state = self.blocks._vanilla_state(block.runtime_id)
                if position == cell and state is not None and _fence_gate(state.name):
                    # The flat passage check preserves uncertainty about the gate's extra layer.
                    return False
                if position != cell and (state is None or state.name == "minecraft:grass_path"
                                         or not (state.collision_boxes or state.dry_collision_boxes)):
                    # The calibrated path keeps its existing dry-stance rules. A floor without
                    # any reported solids supplies no other surface to consider for traversal.
                    continue
                if state is None or not state.unit_cube:
                    return True
        return False

    def traversal_cell(self, cell: Cell) -> bool:
        return (self._traversal_shape_cell(cell) and self.tread_kind(cell) is None
                and not (self.carpet_walking and self.blocks.terrain.walking_carpet(cell))
                and self._departure_stance(cell) is not True)

    def traversal_pose(self, cell: Cell, feet: Point) -> bool:
        if self.traversal_cell(cell):
            return True
        x, height, z = feet
        return (abs(height - cell[1]) > _POSE_TOLERANCE
                and any(self.traversal_cell((bx, cell[1], bz))
                        for bx in _footprint(x) for bz in _footprint(z) if (bx, bz) != cell[::2]))

    def uses_traversal(self, source: Cell, destination: Cell) -> bool:
        return (abs(source[1] - destination[1]) <= 1
                and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) == 1
                and (self.traversal_cell(source) or self.traversal_cell(destination)))

    def traversal_edge(self, source: Cell, destination: Cell, *, feet: Point | None = None) -> bool | None:
        if feet is None:
            height = Surface.TRAVERSAL.stance(self.blocks, source)
            if height is False or height is None:
                return height
            feet = source[0] + .5, height, source[2] + .5
        height = Surface.TRAVERSAL.stance(self.blocks, destination)
        if height is False or height is None:
            return height
        end = destination[0] + .5, destination[2] + .5
        swept = Surface.TRAVERSAL.sweep(self.blocks, feet, end, end_height=height, axis_orders=True)
        return None if swept is None else swept is not False

    def walk_stance(self, cell: Cell) -> bool | None:
        if self.is_door(cell):
            panel = self.blocks._open_door_panel(cell)
            support = self.blocks._door_walk_support(cell)
            if panel is False or support is False:
                return False
            return None if panel is None else support
        if self.carpet_walking and self.blocks.terrain.walking_carpet(cell):
            return self.blocks.terrain.carpet_walk_stance(cell)
        if any(plate == cell for plate, _ in self.rules.pressure_passages):
            return self.pressure_stance(cell)
        if self.tread_kind(cell) is not None:
            level = Surface.TREAD.stance(self.blocks, cell)
            return None if level is None else level is not False
        if self.traversal_cell(cell):
            level = Surface.TRAVERSAL.stance(self.blocks, cell)
            return None if level is None else level is not False
        return self._departure_stance(cell)

    def _departure_stance(self, cell: Cell) -> bool | None:
        stance = self._level_stance(cell)
        if cell == self.origin and stance is not True:
            x, y, z = cell
            if any((state := self.blocks._observed_vanilla(self.blocks.observed_block((x, h, z)))) is not None
                   and state.name == "minecraft:vine" for h in (y, y + 1)):
                feet = x + .5, y, z + .5
                return self.blocks.terrain.level_walk_clearance(feet, feet)
        return stance

    def _level_stance(self, cell: Cell) -> bool | None:
        stance = self.blocks.terrain.flat_stance(cell, allow_vegetation=True)
        if stance is False and self.grass_path_walking is not None and self.grass_path_walking():
            return self.blocks.terrain.dry_grass_path_stance(cell)
        return stance

    def _observed_goal_tread_height(self, cell: Cell) -> float | Literal[False] | None:
        if self.tread_kind(cell) is not None:
            return Surface.TREAD.stance(self.blocks, cell)
        if self._traversal_shape_cell(cell):
            return Surface.TRAVERSAL.stance(self.blocks, cell)
        x, y, z = cell
        if self.blocks.observed_block(cell) is None or self.blocks.observed_block((x, y - 1, z)) is None:
            return None
        return False

    def _goal_feet(self, cell: Cell, eye: Point | None, *, edge_pose: bool = False) -> Point | None:
        tread = not edge_pose and self.tread_kind(cell) is not None
        traversal = not (edge_pose or tread) and self._traversal_shape_cell(cell)
        if eye is not None:
            feet = eye[0], eye[1] - 1.62, eye[2]
            if edge_pose or tread or traversal or self.traversal_pose(cell, feet):
                return feet
        if tread or traversal:
            height = (Surface.TRAVERSAL if traversal else Surface.TREAD).stance(self.blocks, cell)
            if height is not None and height is not False:
                return cell[0] + .5, height, cell[2] + .5
        return None

    def _traversal_only_stance(self, cell: Cell, eye: Point | None) -> bool:
        feet = None if eye is None else (eye[0], eye[1] - 1.62, eye[2])
        if feet is not None and self.traversal_pose(cell, feet):
            height = Surface.TRAVERSAL.footing(self.blocks, feet)
        elif self.traversal_cell(cell):
            height = Surface.TRAVERSAL.stance(self.blocks, cell)
        else:
            return False
        return height is not None and height is not False

    def _follow_stop_feet(self, cell: Cell) -> Point | None:
        if self.is_door(cell) or any(plate == cell for plate, _ in self.rules.pressure_passages):
            return None
        if self.traversal_cell(cell):
            height = Surface.TRAVERSAL.stance(self.blocks, cell)
        elif self.walk_stance(cell) is True:
            height = Surface.TREAD.stance(self.blocks, cell)
        else:
            return None
        if height is None or height is False:
            return None
        return cell[0] + .5, height, cell[2] + .5

    def _region_step_cost(self, source: Cell, destination: Cell) -> Fraction | None:
        # Scope: ordinary adjacent dry steps. Long/vertical compound motion
        # cannot silently bypass the region estimate.
        if not self.rules._ordinary_step(source, destination):
            return None
        return self.rules._region_cost((source[0] + .5, source[1], source[2] + .5),
                                       (destination[0] + .5, destination[1], destination[2] + .5))

    def check_goal(
        self, goal: _GoalState, cell: Cell, *, eye: Point | None = None,
        visibility_standing: Callable[[], bool] | None = None,
        edge_pose: bool = False,
    ) -> tuple[bool | None, tuple[BlockFaceMatch, ...]]:
        if self.rules._ordinary_steps_only and self._region_step_cost(cell, cell) is None:
            return False, ()
        # Traversal over partial-height surfaces does not establish a block interaction stance.
        edited_blocks = self.blocks if isinstance(self.blocks, _EditedBlockView) else None
        feet = self._goal_feet(cell, eye, edge_pose=edge_pose) if goal.includes_near else None
        return goal.check(cell, eye=eye, visibility_standing=visibility_standing,
                          edited_blocks=edited_blocks,
                          interaction_stance=self._interaction_stance if self.grass_path_walking else None,
                          edge_pose=edge_pose, feet=feet, traversal_only=self._traversal_only_stance)

    def _interaction_stance(self, cell: Cell) -> bool | None:
        return self.blocks.terrain.flat_stance(cell, allow_vegetation=True)

    def in_bounds(self, cell: Cell) -> bool:
        return self._min_y <= cell[1] <= self._max_y and self._in_horizontal_bounds(cell)

    def _in_horizontal_bounds(self, cell: Cell) -> bool:
        return (abs(cell[0] - self.origin[0]) <= self.rules.search_radius
                and abs(cell[2] - self.origin[2]) <= self.rules.search_radius)

    def permits_diagonal_rise(self) -> bool:
        rules = self.rules
        return (self.allow_gap and self.allow_vertical and self.ascent_jump_boost == 0
                and not rules._ordinary_steps_only and rules.max_digs == rules.max_placements == 0
                and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages))

    def permits_shallow_arrival(self) -> bool:
        rules = self.rules
        return (self.allow_water and rules.max_digs == rules.max_placements == 0
                and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages))

    def shallow_arrival(self, source: Cell, landing: Cell, *, entry=False) -> bool | None:
        if not self.permits_shallow_arrival() or not self.in_bounds(landing):
            return False
        shore = self.blocks.terrain.shallow_arrival(source, landing, in_bounds=self.in_bounds)
        return (not entry or self._water_entry_allowed(shore)) if isinstance(shore, _WadingShore) else shore

    def wading_start(self, cell):
        return (self.allow_water and cell == self.origin
                and self.blocks.terrain.shallow_footing(cell) is True)

    def _water_entry_allowed(self, shore: _WaterShore) -> bool:
        # Keep admission separate from the geometry rechecked mid-swim.
        if (isinstance(shore, _WadingShore) and self._air_supply is not None
                and not shore.entry_air_fits(self._air_supply())):
            return False
        return self._water_entry_filter is None or self._water_entry_filter(shore)

    def _water_shore(self, source: Cell, landing: Cell, span: int, *, bounded: bool = True):
        if not self.allow_water:
            return False
        x, y, z = landing
        if y == source[1] + 1:
            if not self.wading_start(source) or not span:
                return False
            if bounded and not self.in_bounds((x + (x - source[0]) // span, y, z + (z - source[2]) // span)):
                return False
            return self.blocks.terrain.wading_exit(source, landing)
        if x != source[0] and z != source[2]:
            return self.blocks.terrain.bent_water_crossing(
                source, landing, in_bounds=self.in_bounds if bounded else None, allow_ice=self.permits_shallow_arrival())
        dx, dz = (x - source[0]) // span, (z - source[2]) // span
        shore = self.blocks.terrain.still_water_crossing(source, dx, dz, span) if span in _WATER_SPANS else False
        if shore is False:
            roofed = self.blocks.terrain.roofed_water_crossing(source, dx, dz, span)
            if isinstance(roofed, _RoofedWaterShore):
                return roofed if not bounded or self.in_bounds(landing) else False
            shore = self.blocks.terrain.wading_water_crossing(source, dx, dz, span)
            if roofed is None and shore is False:
                return None
        if isinstance(shore, _WadingShore):
            return shore if not bounded or (self.in_bounds(landing)
                                             and self.in_bounds((x + dx, y, z + dz))) else False
        if shore is False and 4 <= span <= 16 and self.permits_shallow_arrival():
            return self.blocks.terrain.surface_lane(source, dx, dz, span, in_bounds=self.in_bounds if bounded else None)
        if not bounded or not isinstance(shore, _OpenWaterShore):
            return shore
        return shore.bounded(landing, dx, dz, self.in_bounds)

    def dry_steps(self, nodes, *, level: bool) -> bool:
        """Classify the geometry of a verified path independently of movement policy."""
        return (
            len(nodes) > 1
            and all(abs(a[1] - b[1]) <= (0 if level else 1)
                    and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1 for a, b in pairwise(nodes))
            and all(map(self.blocks.terrain.cruise_stance, nodes))
        )

    def dry_window_exit(self, cell: Cell, used_ascents=()) -> bool:
        """A dry boundary stance can start an ordinary step in a recentered window."""
        x, y, z = cell
        for dx, dz in _HORIZONTAL_STEPS:
            if self._in_horizontal_bounds((x + dx, y, z + dz)):
                continue
            for dy in (0, 1, -1):
                destination = x + dx, y + dy, z + dz
                if (dy == 1 and (cell, destination) in used_ascents
                        or not self._min_y <= y + dy <= self._max_y
                        or not self.blocks.terrain.cruise_stance(destination)):
                    continue
                if self._window_handoff_open(cell, destination, dx, dz):
                    return True
        return False

    def _window_metric(self, goal: _GoalState, *, start: Cell | None = None,
                       static_progress: bool = False) -> Callable[[Cell], int | Fraction] | None:
        low, high = (self._min_y, self._max_y) if self.allow_vertical else (self.origin[1], self.origin[1])
        if not goal.permits_height(low, high, fractional_feet=self._fractional_feet):
            return None
        foot = goal.required_foot()
        if foot is not None and self.walk_stance(foot) is False:
            # Revalidating an already adopted partial's geometric progress
            # must not depend on transient live walking calibration at a
            # *remote* target. Only an exactly known dry path is an exception;
            # this does not make it an executable stance or change planning.
            if not (static_progress and self.grass_path_walking is not None
                    and self.blocks.terrain.dry_grass_path_stance(foot) is True):
                return None
        if isinstance(goal.goal, EntityVisibilityGoal) and goal.point is not None:
            cell = tuple(map(math.floor, goal.point))
            outline, _ = self.blocks._outline_at(cell)
            # A ray from another standing position must hit a full cube that contains its aim point.
            if outline == _UNIT_BOX and self.blocks.terrain.stance_clearance(cell) is False:
                return None
        if goal.children:
            metrics = tuple(metric for child in goal.children
                            if (metric := self._window_metric(child, start=start, static_progress=static_progress)) is not None)
            if not metrics:
                return None
            if isinstance(goal.goal, AllGoal):
                return lambda cell: sum(metric(cell) for metric in metrics)
            # Each alternative must improve on its own best reference distance.
            origin = self.origin
            alternatives = tuple((metric, metric(origin) if start is None else min(metric(origin), metric(start)))
                                 for metric in metrics)
            return lambda cell: min(metric(cell) - baseline for metric, baseline in alternatives)
        return goal.progress_distance if goal.progress_distance(self.origin) is not None else None

    def _sphere_intersects_window(self, point: Point, radius: float, *, margin: int = 0) -> bool:
        def nearest_column(coordinate, center):
            cells = self.rules.search_radius + margin
            upper = center + cells + 1
            # A foot center may occupy any part of a cell. The upper edge is
            # already in the next column, even if the footprint straddles it.
            if coordinate >= upper:
                return math.nextafter(upper, -math.inf)
            return max(center - cells, coordinate)

        x, y, z = point
        # Include fractional and wire-rounded foot heights near either bound.
        nearest_y = min(max(y, self._min_y - 1), self._max_y + 1)
        closest = nearest_column(x, self.origin[0]), nearest_y, nearest_column(z, self.origin[2])
        return math.dist(point, closest) <= math.nextafter(radius, math.inf)

    def parkour_edge(self, source: Cell, landing: Cell, *, bounded=True) -> bool | None:
        if not self.allow_parkour:
            return False
        lane = _parkour_lane(source, landing)
        if lane is None:
            return False
        if bounded and (not self.in_bounds(source) or not self.in_bounds(lane[-1])):
            return False
        checks = []
        for i, (x, y, z) in enumerate(lane):
            floor = (x, y - 1, z)
            if 3 <= i < _PARKOUR_STRIDE:
                support = self.blocks._stance_support(floor)
                checks.extend((
                    None if support is None else not support,
                    self.blocks.air(floor, layer=1),
                ))
            else:
                checks.append(self.blocks._parkour_support(floor))
            checks.extend(self.blocks.terrain.stance_clearance((x, y + h, z)) for h in range(4))
        return _terrain_verdict(checks)

    def parkour_steps(self, source, expired, pause, *, adaptive=False, destination=None):
        return self._parkour_chains.steps(self.blocks, source, self.in_bounds, expired, adaptive, destination,
                                          origin=self.origin, pause=pause)

    def parkour_chains(self, source: Cell, expired: Callable[[], bool] | None = None, *,
                       adaptive: bool = True, destination: Cell) -> dict[Cell, _ParkourChain]:
        if self._parkour_chains is None:
            return {}
        return self._parkour_chains.find(self.blocks, source, self.in_bounds, expired, adaptive, destination,
                                         origin=self.origin)

    def permits_ledge(self, depth: int) -> bool:
        limit = self.rules.max_ledge_drop
        return self.allow_dry_ledge_drop and (limit is None or depth <= limit)

    def compact_drop(self, source, destination, start):
        """Require a complete stop without entering the next column."""
        clear = self.blocks.terrain.dry_ledge_drop(source, (destination,))
        if clear is not True:
            return clear
        launch = _ordinary_launch_pose(self.blocks, source, start, drop_floor=destination[1])
        if not isinstance(launch, PlayerSimulationState):
            return launch
        return _ordinary_step_edge(self.blocks, destination, "drop", launch, axial_source=source, compact_drop=True)

    def gap_open(self, source: Cell, destination: Cell) -> bool | None:
        """Check the middle support before committing a level gap jump."""
        middle = tuple((a + b) // 2 for a, b in zip(source, destination, strict=True))
        x, y, z = middle
        # A supported column between the banks is not a gap. Its closed
        # passage or other obstacle retains its own crossing contract.
        floor = (x, y - 1, z)
        if self.permits_shallow_arrival() and self.blocks.terrain.ice_gap(source, destination) is not None:
            return True
        support = self.blocks._stance_support(floor)
        if support is True:
            return False
        boxes = self.blocks.observed_block_collision_boxes(floor)
        low, high = .5 - _PLAYER_HALF_WIDTH, .5 + _PLAYER_HALF_WIDTH
        if boxes is not None and any(
            15 / 16 <= box[4] <= 1.0 and box[0] < high and box[3] > low
            and box[2] < high and box[5] > low for box in boxes
        ):
            return False
        return None if support is None or boxes is None else True

    def ordinary_edge(self, source: Cell, destination: Cell, *, start=None, supported_launch=False):
        dx = abs(destination[0] - source[0])
        dz = abs(destination[2] - source[2])
        dy = destination[1] - source[1]
        if self.allow_vertical and (
            _is_dry_ledge_drop(source, destination) and self.permits_ledge(-dy)
            or self.allow_short_descent and dy == -1 and dx + dz == 1
            and not self.in_bounds(_runout(source, destination))
        ):
            return self.compact_drop(source, destination, start)
        if self.allow_gap and dy == 0 and (
            _is_gap_jump(source, destination) or start is not None and max(dx, dz) == 1
        ):
            kind = "jump"
        elif self.allow_short_descent and self.allow_vertical and dy == -1 and max(dx, dz) == 1:
            kind = "drop"
        else:
            return False
        gap = self.gap_open(source, destination) if _is_gap_jump(source, destination) else True
        if gap is False:
            return False
        stance = self._level_stance(destination)
        if stance is False:
            return False
        # Unknown terrain beyond the lip matters only if takeoff is possible.
        wet = (self.blocks.terrain.ice_gap(source, destination)
               if _is_gap_jump(source, destination) and self.permits_shallow_arrival() else None)
        launch = _ordinary_launch_pose(self.blocks, source, start, allow_ice=wet is not None, water_gap=wet)
        if launch is False:
            return False
        if launch is None or stance is None or gap is None:
            return None
        edge = _ordinary_step_edge(self.blocks, destination, kind, launch, allow_ice=wet is not None)
        if isinstance(edge, _OrdinaryEdge) or kind != "drop" or not self.allow_gap:
            return edge
        # A validated dry departure may use a genuinely supported stationary
        # one-step hop, never a speculative running or parkour launch.
        hop = _ordinary_step_edge(self.blocks, destination, "jump", launch,
                                  immediate_jump=supported_launch or self.pickup_descent)
        return None if edge is None and hop is False else hop

    def edge(self, source: Cell, destination: Cell, *, check_descent_source: bool = True,
             bounded: bool = True, ascent_start: tuple[Point, tuple[float, float]] | None = None,
             tread_origin: Point | None = None, allow_ordinary: bool = True,
             ordinary_start=None, allow_parkour: bool = True, shallow_arrival: bool = False) -> bool | None:
        if shallow_arrival:
            return self.shallow_arrival(source, destination, entry=True)
        if not self._min_y <= destination[1] <= self._max_y or (bounded and not self._in_horizontal_bounds(destination)):
            return False
        if self.rules._ordinary_steps_only and self._region_step_cost(source, destination) is None:
            return False
        for plate, door in self.rules.pressure_passages:
            if destination == plate and source != plate:
                space = self.pressure_space(plate, door)
                if space is not True:
                    return space
        if _is_diagonal_rise(source, destination):
            return allow_ordinary and self.permits_diagonal_rise() and self.blocks.terrain.diagonal_rise(source, destination)
        if self.wading_start(source):
            dx, dz = abs(destination[0] - source[0]), abs(destination[2] - source[2])
            if destination[1] != source[1] + 1:
                return False
            shore = self._water_shore(source, destination, dx + dz, bounded=bounded)
            if isinstance(shore, _WadingShore):
                return self._water_entry_allowed(shore)
            return shore
        platform = self.ladder_platform_edge(source, destination)
        if platform is not False:
            return platform
        ladder = self.ladder_edge(source, destination, bounded=bounded)
        if ladder is True:
            return True
        if is_stair_ascent(source, destination):
            stairs = stair_edge(self.blocks, source, destination, allow_path_door=(
                self.allow_door and self.grass_path_walking is not None and self.grass_path_walking()
            )) if self.allow_gap and self.allow_vertical else False
            return None if stairs is False and ladder is None else stairs
        if is_stair_ascent(destination, source):
            stairs = stair_edge(self.blocks, destination, source) if self.allow_gap and self.allow_vertical else False
            return None if stairs is False and ladder is None else stairs
        if self.is_door(source) or self.is_door(destination):
            if source[1] != destination[1] or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1:
                return False
            checks = [self.walk_stance(source), self.walk_stance(destination)]
            for cell in (source, destination):
                checks.append(self.blocks._door_walk_support(cell))
                if self.is_door(cell):
                    panel = self.blocks._open_door_panel(cell)
                    checks.append(panel if not isinstance(panel, tuple) else source[panel[0]] == destination[panel[0]])
            return _terrain_verdict(checks)
        if any(plate in (source, destination) for plate, _ in self.rules.pressure_passages):
            if source[1] != destination[1] or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1:
                return False
            checks = self.walk_stance(source), self.walk_stance(destination)
            return _terrain_verdict(checks)
        uses_traversal = self.uses_traversal(source, destination)
        if uses_traversal:
            traversed = self.traversal_edge(source, destination, feet=tread_origin)
            if traversed is True or source[1] == destination[1]:
                return traversed
        if self.carpet_walking and (self.blocks.terrain.walking_carpet(source) or self.blocks.terrain.walking_carpet(destination)):
            if source[1] != destination[1] or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1:
                return False
            allow_path = self.grass_path_walking is not None and self.grass_path_walking()
            stances = tuple(self.blocks.terrain.carpet_walk_stance(cell, allow_path=allow_path)
                            for cell in (source, destination))
            return _terrain_verdict(stances)
        parkour = self.parkour_edge(source, destination, bounded=bounded) if (
            self.allow_parkour and allow_parkour
        ) else False
        if parkour is True:
            return True
        if self.uses_tread(source, destination):
            return tread_edge(self, source, destination, tread_origin=tread_origin, allow_ordinary=allow_ordinary)
        shore = False
        if (span := _water_crossing_span(source, destination)) is not None:
            shore = self._water_shore(source, destination, span, bounded=bounded)
            if isinstance(shore, _WaterShore):
                if self._water_entry_allowed(shore):
                    return True
                shore = False
            if not _is_lower_slab_lane(source, destination):
                return None if shore is False and parkour is None else shore
        if _is_lower_slab_lane(source, destination):
            if not self.allow_lower_slab_lane or (bounded and not self.in_bounds(source)):
                return shore
            span = abs(destination[0] - source[0]) + abs(destination[2] - source[2])
            dx, dz = (destination[0] - source[0]) // span, (destination[2] - source[2]) // span
            slab = self.blocks.terrain.lower_slab_lane(source, dx, dz, span)
            return None if slab is False and shore is None else slab
        if _is_gap_jump(source, destination):
            gap = self.blocks.terrain.gap_jump(source, destination) if self.allow_gap else False
            if gap is True or not allow_ordinary:
                return gap
            ordinary = self.ordinary_edge(source, destination, start=ordinary_start)
            return True if isinstance(ordinary, _OrdinaryEdge) else None if gap is None else ordinary
        if source[1] == destination[1]:
            if (allow_parkour and self.allow_parkour
                    and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) > 1):
                return False
            return self._level_stance(destination)
        if not self.allow_vertical:
            return False
        if destination[1] > source[1]:
            if _is_ladder_climb(source, destination):
                return ladder
            if self.ascent_jump_boost == 0:
                return destination[1] - source[1] == 1 and self.blocks.terrain.ascent_step(source, destination)
            if (self.ascent_jump_boost is None or destination[1] - source[1] != 1
                    or abs(destination[0] - source[0]) + abs(destination[2] - source[2]) != 1):
                return False
            speed = _JUMP_TAKEOFF_SPEED + _JUMP_BOOST_PER_LEVEL * self.ascent_jump_boost
            frames = self.blocks.terrain.boosted_ascent_frames(source, destination, speed, start=ascent_start)
            return None if frames is None else bool(frames)
        if _ladder_descent_geometry(source, destination) is not None:
            return ladder
        if source[1] - destination[1] == 1 and all(source[a] != destination[a] for a in (0, 2)):
            ordinary = self.ordinary_edge(source, destination, start=ordinary_start) if allow_ordinary else False
            return True if isinstance(ordinary, _OrdinaryEdge) else ordinary
        # Both ledge drivers must clear the lip. Reject flat ground
        # before reading the full lane or simulating a shorter stop.
        ledge = _is_dry_ledge_drop(source, destination)
        if (ledge
                and self.blocks.terrain.stance_clearance((destination[0], source[1] - 1, destination[2])) is False):
            return False
        descent = self._descent_edge(source, destination, bounded, check_descent_source)
        if descent is True or not allow_ordinary:
            return descent
        ordinary = self.ordinary_edge(source, destination, start=ordinary_start)
        return True if isinstance(ordinary, _OrdinaryEdge) else None if descent is None else ordinary

    def supported_step_candidate(self, source, destination, start, *, bounded=True):
        """Check an ordinary gap or descent from the actual stationary pose."""
        if (start is None or not self._min_y <= destination[1] <= self._max_y
                or bounded and not self._in_horizontal_bounds(destination)):
            return False
        base = self.edge(source, destination, bounded=bounded, allow_ordinary=False)
        if base is None:
            # Repeat full admission from the actual pose. Only a verified
            # ordinary trajectory can resolve an uncertain crossing.
            return self.edge(source, destination, bounded=bounded, ordinary_start=start) is True
        if base is True and not _is_gap_jump(source, destination):
            return False
        edge = self.ordinary_edge(source, destination, start=start, supported_launch=True)
        return isinstance(edge, _OrdinaryEdge) and edge.kind in ("drop", "jump")

    def _descent_edge(self, source, destination, bounded, check_descent_source):
        buffer = _runout(source, destination)
        buffer_in_bounds = not bounded or self.in_bounds(buffer)
        if not buffer_in_bounds and not self.allow_short_descent:
            return False
        if _is_dry_ledge_drop(source, destination):
            last = _runout(destination, buffer)
            return self.blocks.terrain.dry_ledge_drop(source, (destination, buffer, last)) if (
                self.permits_ledge(source[1] - destination[1]) and buffer_in_bounds and (not bounded or self.in_bounds(last))
            ) else False
        if source[1] - destination[1] != 1:
            return False
        if (buffer_in_bounds and self.allow_short_descent and self.grass_path_walking is not None
                and self.grass_path_walking() and self.blocks.terrain.dry_grass_path_stance(destination) is not False):
            return self.blocks.terrain.short_descent(source, destination, buffer, path_landing=True)
        required = (
            self.blocks.terrain.flat_stance(source, allow_vegetation=True) if check_descent_source else True,
            self.blocks.terrain.descent_landing(destination),
        )
        if False in required:
            return False
        clearance = self.blocks.terrain.descent_landing(buffer, runout=True)
        if not buffer_in_bounds:
            # Only the short motion can read the runout without entering it.
            if clearance is True:
                return False
            clearance = self.blocks.terrain.short_descent(source, destination, buffer)
        elif clearance is not True and self.allow_short_descent:
            short = self.blocks.terrain.short_descent(source, destination, buffer)
            if short is not False:
                clearance = short
        if clearance is False:
            return False
        return True if clearance is True and all(required) else None

    def ladder_edge(self, source: Cell, destination: Cell, *, bounded: bool = True) -> bool | None:
        if not self.allow_ladder or not self.allow_vertical:
            return False
        if _is_ladder_climb(source, destination):
            return self._ladder_climb(source, destination)
        if (descent := _ladder_descent_geometry(source, destination)) is not None:
            return self._ladder_descent(descent, source[1], destination[1], bounded=bounded)
        return False

    def _ladder_checks(self):
        # Candidate heights share rungs, backing and clearance. A new proof
        # or a missing-section probe must record its own layer reads.
        blocks = self.blocks
        terrain = blocks.terrain
        reads = getattr(blocks, "_collect_navigation_reads", None)
        if reads is None or not reads.current or blocks._missing_sections is not None:
            return terrain.ladder_rung, terrain.ladder_backing, terrain.stance_clearance
        scope = blocks.dimension_id, blocks._navigation_revision, ref(reads)
        if self._ladder_scope != scope:
            self._ladder_scope = scope
            self._ladder_cells = tuple(lru_cache(maxsize=4096)(check) for check in (
                terrain.ladder_rung, terrain.ladder_backing, terrain.stance_clearance))
        return self._ladder_cells

    def _ladder_moves(self, source: Cell, dx: int, dz: int, up: Fraction, down: Fraction):
        if not self.allow_ladder or not self.allow_vertical:
            return
        x, y, z = source
        for direction, rx, rz, fx, fz, levels, cost in (
            (1, x + _LADDER_APPROACH * dx, z + _LADDER_APPROACH * dz, -dx, -dz,
             range(y, self._ladder_max_y), up),
            (-1, x + dx, z + dz, dx, dz, range(y - 1, self._ladder_min_y - 1, -1), down),
        ):
            facing = _HORIZONTAL_FACES[fx, 0, fz]
            check_rung, backing = self.blocks.terrain.ladder_rung, self.blocks.terrain.ladder_backing
            for height, rung_y in enumerate(levels, 1):
                if height > 1:
                    check_rung, backing, _ = self._ladder_checks()
                if check_rung((rx, rung_y, rz), facing) is False or backing((rx - fx, rung_y, rz - fz)) is False:
                    break
                neighbor = (x + _LADDER_STRIDE * dx, y + direction * height, z + _LADDER_STRIDE * dz)
                if (is_stair_ascent(source, neighbor) or is_stair_ascent(neighbor, source)) and (
                    self.ladder_edge(source, neighbor, bounded=False) is not True
                ):
                    continue  # The regular stair candidate also carries an unknown ladder edge.
                yield direction * height, _LADDER_STRIDE, height * cost

    def _ladder_column(self, rung: Cell, dx: int, dz: int, top: int) -> bool | None:
        x, bottom, z = rung
        facing = _HORIZONTAL_FACES[-dx, 0, -dz]
        first = self.blocks.terrain.ladder_rung(rung, facing)
        if first is False:
            return False
        check_rung, backing, _ = self._ladder_checks()
        required = [first]
        required.extend(check_rung((x, y, z), facing) for y in range(bottom + 1, top))
        required.extend(backing((x + dx, y, z + dz)) for y in range(bottom, top))
        return _terrain_verdict(required)

    def ladder_platform_edge(self, source: Cell, destination: Cell) -> bool | None:
        if not self.allow_ladder or not self.allow_vertical or self.ascent_jump_boost != 0:
            return False
        platform = _ladder_platform_geometry(source, destination)
        if platform is None:
            return False
        ladder, (x, y, z) = platform.ladder, platform.hatch
        low = platform.lower[1]
        column = self._ladder_column(ladder.at(0, low), ladder.dx, ladder.dz, y)
        hatch = self.blocks.observed_block(platform.hatch)
        if column is False or hatch is not None and hatch.is_air is True:
            return False
        state = None if hatch is None else self.blocks._vanilla_state(hatch.runtime_id)
        if state is None:
            return None
        if (not (state.name == "minecraft:trapdoor" or state.name.endswith("_trapdoor"))
                or not state.collision_boxes or len(state.collision_boxes) != 1):
            return False
        panel, = state.collision_boxes
        axis, sign = (0, ladder.dx) if ladder.dx else (2, ladder.dz)
        if panel[1] != 0 or panel[4] != 1 or panel[axis + 3] - panel[axis] >= .5:
            return False
        required = [column, self.walk_stance(platform.lower), self.walk_stance(platform.upper),
                    self.blocks.terrain.ladder_backing(ladder.at(0, low - 1)),
                    self.blocks.terrain.ladder_backing(ladder.at(-1, low - 1)),
                    self.blocks.terrain.ladder_backing((platform.upper[0], y, platform.upper[2])),
                    self.blocks.terrain.stance_clearance(ladder.at(-1, low)),
                    self.blocks.terrain.stance_clearance(ladder.at(-1, low + 1)),
                    self.blocks.air(platform.hatch, layer=1)]
        if (verdict := _terrain_verdict(required)) is not True:
            return verdict
        face = panel[axis] if sign > 0 else panel[axis + 3]
        corner = (x, y, z)
        feet = [x + .5, float(y), z + .5]
        feet[axis] = corner[axis] + face - sign * _PLAYER_HALF_WIDTH
        feet = tuple(feet)
        terrain = _capture_terrain(self.blocks, feet, ladder=True)
        if (feet := _collision_pose(terrain, feet)) is None:
            return None
        body = terrain.body(feet)
        boxes = terrain.boxes(body)
        if _feet_support(body, boxes, .00003) != y:
            return False
        model = PlayerSimulationState(feet, (0., 0., 0.), True, platform.exit_yaw, terrain)
        return _ladder_platform_jump(model, platform.upper, launch=True)

    def plain_approach(self, source: Cell, dx: int, dz: int) -> bool:
        """Rule out compound strides on a known full floor, without admitting a walk."""
        x, y, z = source
        first = x + dx, y, z + dz
        second = x + 2 * dx, y, z + 2 * dz
        if not self._in_horizontal_bounds(second):
            return False
        # Neither an ascending stair nor the first rung of a ladder can
        # occupy the air ahead. Keep separate ladder/platform generation.
        if self.blocks.air(first) is not True or self.blocks.air(second) is not True:
            return False
        floor = first[0], y - 1, first[2]
        # A full support rules out a level gap, a slab lane and descending
        # stairs. A ledge drop would have to clear the same solid cell.
        if (not self.blocks._has_full_collision(floor) or self.blocks._stance_support(floor) is not True
                or self.blocks.terrain.stance_clearance(floor) is not False):
            return False
        # A straight or turning swim can enter on the second column.
        return (not self.allow_water or self.blocks.terrain.still_water(floor) is False
                and self.blocks.terrain.still_water((second[0], y - 1, second[2])) is False)

    def _moves_toward(self, source: Cell, dx: int, dz: int, moves, up: Fraction, down: Fraction, walk: Fraction):
        x, y, z = source
        # A ladder includes support, ascent/descent and settling through its horizontal approach.
        # Compare it with parkour using at least the cost of that much level walking.
        ladder_floor = _LADDER_STRIDE * walk if self._parkour_chains is not None else 0
        for dy, stride, cost in moves:
            yield (x + stride * dx, y + dy, z + stride * dz), stride, cost
        for dy, stride, cost in self._ladder_moves(source, dx, dz, up, down):
            yield (x + stride * dx, y + dy, z + stride * dz), stride, max(ladder_floor, cost)
        if not self.allow_ladder or not self.allow_vertical or self.ascent_jump_boost != 0:
            return
        rx, rz = x + _LADDER_APPROACH * dx, z + _LADDER_APPROACH * dz
        if self.blocks.terrain.ladder_rung((rx, y, rz), _HORIZONTAL_FACES[-dx, 0, -dz]) is True:
            for rung_y in range(y, self._ladder_max_y):
                if self.blocks.terrain.ladder_rung((rx, rung_y, rz), _HORIZONTAL_FACES[-dx, 0, -dz]) is False:
                    break
                top = rung_y + 2
                for side in (-1, 1):
                    yield (rx + dz * side, top, rz - dx * side), _LADDER_STRIDE, max(ladder_floor, up * (top - y))
        facing = _HORIZONTAL_FACES[dx, 0, dz]
        for side in (-1, 1):
            rx, rz = x + dz * side, z - dx * side
            if self.blocks.terrain.ladder_rung((rx, y - 2, rz), facing) is not True:
                continue
            for rung_y in range(y - 2, self._ladder_min_y - 1, -1):
                if self.blocks.terrain.ladder_rung((rx, rung_y, rz), facing) is False:
                    break
                yield (rx + _LADDER_APPROACH * dx, rung_y, rz + _LADDER_APPROACH * dz), _LADDER_STRIDE, (
                    max(ladder_floor, down * (y - rung_y))
                )

    def _ladder_deck_cell(self, cell: Cell) -> bool | None:
        x, y, z = cell
        required = [self.blocks.terrain.ladder_backing((x, y - 1, z))]
        required.extend(self.blocks.terrain.stance_clearance((x, height, z)) for height in range(y, y + 3))
        return _terrain_verdict(required)

    def ladder_deck(self, landing: Cell, dx: int, dz: int) -> tuple[Cell, ...]:
        cells = []
        x, y, z = landing
        while self.in_bounds((x, y, z)) and self._ladder_deck_cell((x, y, z)) is True:
            cells.append((x, y, z))
            x += dx
            z += dz
        return tuple(cells)

    def _ladder_climb(self, source: Cell, landing: Cell) -> bool | None:
        sx, sy, sz = source
        tx, ty, tz = landing
        dx, dz = (tx - sx) // _LADDER_STRIDE, (tz - sz) // _LADDER_STRIDE

        def at(step, y):
            return sx + step * dx, y, sz + step * dz

        column = self._ladder_column(at(_LADDER_APPROACH, sy), dx, dz, ty)
        if column is False:
            return False
        _, backing, clear = self._ladder_checks()
        required = [column, self._ladder_deck_cell(landing), backing(at(0, sy - 1)),
                    backing(at(1, sy - 1)), backing(at(_LADDER_APPROACH, sy - 1)),
                    clear(source), clear(at(0, sy + 1))]
        required.extend(clear(at(1, y)) for y in range(sy, ty + 3))
        required.extend(clear(at(_LADDER_APPROACH, y)) for y in range(ty, ty + 3))
        return _terrain_verdict(required)

    def _ladder_descent(self, ladder: _LadderDescent, top: int, bottom: int, *, bounded: bool) -> bool | None:
        at = ladder.at
        # A handoff recenters on the launch and still needs room for the bottom runout.
        if (bounded or self.rules.search_radius <= _LADDER_STRIDE) and not self.in_bounds(at(-_LADDER_STRIDE, bottom)):
            return False
        column = self._ladder_column(at(0, bottom), ladder.dx, ladder.dz, top)
        if column is False:
            return False
        # The top launch overlaps the backing behind the lip. The bottom exit
        # crosses two clear columns in front of the backed ladder.
        _, backing, clear = self._ladder_checks()
        required = [column, backing(at(2, top - 1))]
        required.extend(backing(at(step, bottom - 1)) for step in range(-_LADDER_STRIDE, 1))
        required.extend(clear(at(step, y)) for step in (0, 1, 2) for y in range(top, top + 3))
        required.extend(clear(at(step, y)) for step in (-2, -1) for y in range(bottom, top + 2))
        required.extend(clear(at(-_LADDER_STRIDE, y)) for y in range(bottom, bottom + 3))
        return _terrain_verdict(required)

    def plan(self, start: Cell, goal: _GoalState, **options) -> NavigationPlan:
        with self.blocks._cache_navigation_blocks() if isinstance(self.blocks, BlockView) else nullcontext():
            return _finish_navigation_search(self._plan_steps(start, goal, **options))

    def _plan_steps(
        self, start: Cell, goal: _GoalState, *, limit: int | None,
        launch: SearchLaunch, resources: _NavigationEditResources, window: SearchWindow,
        expired: Callable[[], bool] | None = None,
        should_pause: Callable[[], bool] | None = None,
    ) -> Generator[int, None, NavigationPlan]:
        search = StandingSearch(self, start, goal, launch, resources, window, limit, expired, should_pause)
        plan = yield from search.plans()
        if (plan.status != "partial" or not search.exit_axes or self.allow_parkour
                or not isinstance(goal.goal, (FootGoal, XZGoal, NearXZGoal))):
            return plan
        drops = [(a, b) for a, b in pairwise(plan.nodes)
                 if _is_dry_ledge_drop(a, b) and self.edge(b, a) is False]
        credit = search.exit_credit(plan.expanded)
        if not credit or not drops:
            return plan
        # Walkable steps after the last drop can still end in a pocket.
        # Share one allowance across the first and last landings.
        checks = (drops[0], drops[-1]) if len(drops) > 1 else drops
        # A fitting goal can still be across a wall. Probe the final
        # landing first before spending the shared credit uphill.
        final = not search.goal_bounds.axial_exits(plan.endpoint, self.rules.search_radius)
        if final:
            checks = reversed(checks)
        for source, landing in checks:
            future = StandingSearch(
                self._with_origin(landing), landing, goal,
                SearchLaunch(placements=launch.placements, used_ascents=launch.used_ascents),
                resources, SearchWindow(window_origins=window.window_origins | {landing}),
                plan.expanded + credit, expired, should_pause)
            if future.admit() is not None or future.select_passes() is not None:
                break
            future.expanded = search.expanded
            probe = SearchPass(future, False, False)
            decision = yield from probe.check_landing(
                search, source, plan, turn=len(drops) == 1, final=final)
            if decision is not None:
                return decision
        return replace(plan, expanded=search.expanded)
