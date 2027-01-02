"""Resolve and evaluate observed goals, interaction probes and traversal geometry."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cache
import math
from typing import Literal

from ._water_terrain import _ICE_TURN_LEG
from .simulation import (
    _PLAYER_HALF_WIDTH, _PLAYER_HEIGHT, PlayerSimulationControls, PlayerSimulationState, simulate_player_step,
)
from .block_raycast import (
    BlockRaycastResult, _UNIT_BOX, _block_interaction_probe, _trace_blocks,
)
from .blocks import _ORDINARY_MINING_REACH
from .block_view import BlockView, FACE_OFFSETS, _terrain_verdict
from .entity_cursor import Box

from .navigation import (
    AllGoal, AnyGoal, BlockFaceGoal, BlockFaceMatch, BlockInteractionGoal, BlockInteractionMatch,
    BlockPlacementGoal, BlockPlacementMatch, BoxGoal, Cell, EntityNearGoal, EntityVisibilityGoal, FootGoal, NavigationGoal,
    NearGoal, NearXZGoal, Point, XZGoal, YGoal, _HORIZONTAL_FACES, _HORIZONTAL_STEPS, _LADDER_APPROACH,
    _matches_by_cell, _LADDER_STRIDE, _LOWER_SLAB_STRIDES, _OutlineAt, _STANDING_HEAD_HEIGHT,
)


class _VisibilityBudgetExhausted(Exception):
    pass


class _VisibilityScanBudget:
    def __init__(self, limit: int, expired: Callable[[], bool] | None = None):
        self._remaining = limit
        self._expired = expired

    def check_deadline(self) -> None:
        if self._expired is not None and self._expired():
            raise _VisibilityBudgetExhausted

    def visit_cell(self) -> None:
        self.check_deadline()
        if self._remaining <= 0:
            raise _VisibilityBudgetExhausted
        self._remaining -= 1


@dataclass(frozen=True, slots=True)
class _GoalState:
    goal: NavigationGoal
    point: Point | None = None
    block_exists: bool | None = None
    children: "tuple[_GoalState, ...]" = ()
    interaction_probe: Callable[[Point], BlockRaycastResult] | None = None
    visibility_probe: Callable[[Point, _OutlineAt | None], bool | None] | None = None

    includes_near: bool = field(init=False, compare=False, repr=False)
    _children_by_cell: dict[Cell, tuple[_GoalState, ...]] | None = field(
        init=False, default=None, compare=False, repr=False,
    )

    def replay_endpoint(self, graph, cell: Cell) -> bool:
        """A repriced route must still end at a goal without interaction matches."""
        return graph.check_goal(self, cell) == (True, ())

    def matches_cell(self, cell: Cell) -> bool:
        """Check this goal's current cell witness without graph admission."""
        return self.check(cell)[0] is True

    def __post_init__(self):
        # Filtering replaces children without changing the public goal.
        # Derive both shortcuts from the active alternatives each time.
        near = isinstance(self.goal, (NearGoal, EntityNearGoal)) or any(c.includes_near for c in self.children)
        object.__setattr__(self, "includes_near", near)
        if not isinstance(self.goal, AnyGoal):
            return
        by_cell: dict[Cell, list[_GoalState]] = {}
        for child in self.children:
            # Only skip branches that would reject the cell before any
            # ray or visibility probe. Keep all matches at a shared stand.
            first = child.children[0] if isinstance(child.goal, AllGoal) and child.children else child
            if not isinstance(first.goal, FootGoal):
                return
            by_cell.setdefault(first.goal.position, []).append(child)
        object.__setattr__(self, "_children_by_cell", {cell: tuple(children) for cell, children in by_cell.items()})

    def fixed_walk_goal(self) -> bool:
        """Static geometry for a walk. A radius still needs actual feet at arrival."""
        return isinstance(self.goal, NearGoal) or _matches_by_cell(self.goal)

    def fixed_click_goal(self) -> bool:
        """A fixed target still needs a live ray, including on a prepared route."""
        if isinstance(self.goal, AnyGoal):
            return all(child.fixed_click_goal() for child in self.children)
        return isinstance(self.goal, (BlockInteractionGoal, BlockPlacementGoal))

    def can_forecast(self, graph, *, rolling=False) -> bool:
        # Reach can start between cell centers. For a rolling crossing
        # also exclude the first outside cell and the braking footprint.
        margin = 2 if rolling else 0
        if isinstance(self.goal, NearGoal):
            return not graph._sphere_intersects_window(self.goal.position, self.goal.radius, margin=margin)
        if self.fixed_walk_goal():
            return True
        return self.fixed_click_goal() and bool(
            _GoalBounds.resolve(graph, self).axial_exits(graph.origin, graph.rules.search_radius + margin)
        )

    def moving_points(self) -> tuple[Point | None, ...]:
        if isinstance(self.goal, (EntityNearGoal, EntityVisibilityGoal)):
            return (self.point,)
        return tuple(point for child in self.children for point in child.moving_points())

    def moving_anchors(self) -> tuple[Cell | None, ...]:
        return tuple(None if point is None else tuple(map(math.floor, point)) for point in self.moving_points())

    def same_moving_matches(
        self, other: "_GoalState", bounds: tuple[tuple[int, int] | None, tuple[int, int], tuple[int, int] | None],
        expired: Callable[[], bool], *,
        start_feet: tuple[Cell, Point] | None = None,
        tread_height: Callable[[Cell], float | Literal[False] | None] | None = None,
    ) -> bool:
        if isinstance(self.goal, EntityVisibilityGoal):
            return self.point == other.point
        if not isinstance(self.goal, EntityNearGoal):
            return all(a.same_moving_matches(b, bounds, expired, start_feet=start_feet, tread_height=tread_height)
                       for a, b in zip(self.children, other.children, strict=True))
        if self.point == other.point:
            return True
        if self.point is None or other.point is None or self.moving_anchors() != other.moving_anchors():
            return False

        def same_at(cell, feet=None):
            return self.check(cell, feet=feet)[0] == other.check(cell, feet=feet)[0]

        if start_feet is not None and not same_at(*start_feet):
            return False
        fractional_feet = tread_height is not None
        if self.permits_height(*bounds[1], fractional_feet=fractional_feet) != other.permits_height(
                *bounds[1], fractional_feet=fractional_feet):
            return False
        # Include rounded boundary matches and the full possible tread height for each cell.
        outer = math.nextafter(self.goal.radius, math.inf)
        if not math.isfinite(outer):
            return False
        radius = Fraction(outer)
        before_point, after_point = self.point, other.point
        axes = []
        for axis, (a, b) in enumerate(zip(before_point, after_point, strict=True)):
            offset = 0 if axis == 1 else Fraction(1, 2)
            height_margin = Fraction(1, 2) if axis == 1 and fractional_feet else 0
            low = math.ceil(Fraction(min(a, b)) - offset - radius - height_margin)
            high = math.floor(Fraction(max(a, b)) - offset + radius + height_margin)
            if bounds[axis] is not None:
                low, high = max(low, bounds[axis][0]), min(high, bounds[axis][1])
            if high < low:
                return True
            axes.append((low, high))

        # Leave rounded boundary cases to the same inclusive matcher used by the search.
        inside = math.nextafter(self.goal.radius, -math.inf, steps=2)
        outside = math.nextafter(self.goal.radius, math.inf, steps=2)

        def uniform_match(point, feet_box):
            coordinates = tuple(zip(point, feet_box, strict=True))
            closest = tuple(max(low, min(high, p)) for p, (low, high) in coordinates)
            if math.dist(point, closest) > outside:
                return False
            farthest = tuple(low if abs(p - low) >= abs(p - high) else high
                             for p, (low, high) in coordinates)
            if math.dist(point, farthest) < inside:
                return True
            return None

        # Skip regions that both spheres cover or miss, leaving feet near their boundaries to check.
        pending = [tuple(axes)]
        height_margin = .5 if fractional_feet else 0
        while pending:
            if expired():
                return False
            box = pending.pop()
            (min_x, max_x), (min_y, max_y), (min_z, max_z) = box
            feet_box = ((min_x + .5, max_x + .5), (min_y - height_margin, max_y + height_margin),
                        (min_z + .5, max_z + .5))
            before = uniform_match(before_point, feet_box)
            after = uniform_match(after_point, feet_box)
            if before is not None and after is not None:
                if before != after:
                    return False
                continue
            axis = max(range(3), key=lambda i: box[i][1] - box[i][0])
            low, high = box[axis]
            if low != high:
                middle = (low + high) // 2
                pending.append(box[:axis] + ((middle + 1, high),) + box[axis + 1:])
                pending.append(box[:axis] + ((low, middle),) + box[axis + 1:])
                continue

            cell = min_x, min_y, min_z
            if not same_at(cell):
                return False
            if tread_height is None:
                continue
            cx, cz = min_x + .5, min_z + .5
            # Identical distance components for every height also cover missing terrain.
            a, b = before_point, after_point
            if a[1] == b[1] and abs(cx - a[0]) == abs(cx - b[0]) and abs(cz - a[2]) == abs(cz - b[2]):
                continue
            height = tread_height(cell)
            if height is None or (height is not False and not same_at(cell, (cx, height, cz))):
                return False
        return not expired()

    def _filtered(self, keep) -> "_GoalState | None":
        if not self.children:
            return self if keep(self) else None
        children = tuple(child for item in self.children if (child := item._filtered(keep)) is not None)
        if children == self.children:
            return self
        if not children or (isinstance(self.goal, AllGoal) and len(children) != len(self.children)):
            return None
        return replace(self, children=children)

    def terrain_goal(self) -> "_GoalState | None":
        """Keep alternatives that can be matched by observing terrain."""
        return self._filtered(lambda state: state.point is not None
                              or not isinstance(state.goal, (EntityNearGoal, EntityVisibilityGoal)))

    def unedited_goal(self, graph, start: Cell) -> "tuple[_GoalState | None, frozenset[Cell]]":
        """Retain a dig lower bound only when every alternative needs a solid foot cell cleared."""
        blocked = set()

        def possible(state):
            if not isinstance(state.goal, FootGoal):
                return True
            cell = state.goal.position
            if cell == start or not graph.in_bounds(cell):
                return True
            target = graph.blocks._navigation_dig_target(cell)
            if target is None or not target[0].unit_cube:
                return True
            blocked.add(cell)
            return False

        remaining = self._filtered(possible)
        return remaining, frozenset(blocked) if remaining is None else frozenset()

    def required_foot(self) -> Cell | None:
        if isinstance(self.goal, FootGoal):
            return self.goal.position
        if isinstance(self.goal, AllGoal):
            return next((cell for child in self.children if (cell := child.required_foot()) is not None), None)
        return None

    def cell_heights(self) -> tuple[int, int] | None:
        """Inclusive feet levels shared by window admission and cost estimates."""
        goal = self.goal
        if isinstance(goal, (FootGoal, BlockFaceGoal)):
            return goal.position[1], goal.position[1]
        if isinstance(goal, YGoal):
            return goal.y, goal.y
        if isinstance(goal, BoxGoal):
            return goal.lower[1], goal.upper[1]
        return None

    def permits_height(self, low: int, high: int, *, fractional_feet: bool = False) -> bool:
        if (levels := self.cell_heights()) is not None:
            return low <= levels[1] and levels[0] <= high
        goal = self.goal
        if isinstance(goal, (NearGoal, EntityNearGoal)) and self.point is not None:
            height, radius = Fraction(self.point[1]), Fraction(goal.radius)
            # Tread and slab heights can belong to a rounded feet cell at either half-block boundary.
            half = Fraction(1, 2) if fractional_feet else 0
            return low - half <= height + radius and height - radius <= high + half
        if isinstance(goal, EntityVisibilityGoal) and self.point is not None and low == high:
            head_y = Fraction(low + _STANDING_HEAD_HEIGHT)
            return abs(Fraction(self.point[1]) - head_y) <= Fraction(goal.max_distance)
        if isinstance(goal, (AnyGoal, AllGoal)):
            return (any if isinstance(goal, AnyGoal) else all)(
                child.permits_height(low, high, fractional_feet=fractional_feet) for child in self.children
            )
        return True

    def progress_distance(self, cell: Cell) -> int | Fraction | None:
        """Rank confirmed window endpoints without changing the goal matcher."""
        goal = self.goal
        x, y, z = cell
        if isinstance(goal, (XZGoal, NearXZGoal)):
            distance = (x - goal.position[0]) ** 2 + (z - goal.position[1]) ** 2
            return max(0, distance - Fraction(goal.radius) ** 2) if isinstance(goal, NearXZGoal) else distance
        if isinstance(goal, YGoal):
            return (y - goal.y) ** 2
        if isinstance(goal, BoxGoal):
            return goal._distance_squared(cell)
        if isinstance(goal, (NearGoal, EntityNearGoal, EntityVisibilityGoal)):
            if self.point is None:
                return None
            height = y + Fraction(_STANDING_HEAD_HEIGHT) if isinstance(goal, EntityVisibilityGoal) else y
            radius = goal.max_distance if isinstance(goal, EntityVisibilityGoal) else goal.radius
            center = (x + Fraction(1, 2), height, z + Fraction(1, 2))
            distance = sum((a - Fraction(b)) ** 2 for a, b in zip(center, self.point, strict=True))
            return max(0, distance - Fraction(radius) ** 2)
        if isinstance(goal, BlockFaceGoal):
            if self.block_exists is False:
                return None
            return min(sum((a - b) ** 2 for a, b in zip(cell, target, strict=True))
                       for target in _block_face_cells(goal.position))
        if isinstance(goal, (FootGoal, BlockInteractionGoal, BlockPlacementGoal)):
            if isinstance(goal, BlockPlacementGoal) and self.interaction_probe is None:
                return None
            target = goal.destination if isinstance(goal, BlockPlacementGoal) else goal.position
            return (x - target[0]) ** 2 + (y - target[1]) ** 2 + (z - target[2]) ** 2
        return None

    def check(
        self, cell: Cell, *, eye: Point | None = None, visibility_standing: Callable[[], bool] | None = None,
        edited_blocks: "BlockView | None" = None,
        interaction_stance: Callable[[Cell], bool | None] | None = None,
        edge_pose: bool = False,
        feet: Point | None = None,
        traversal_only: Callable[[Cell, Point | None], bool] | None = None,
    ) -> tuple[bool | None, tuple[BlockFaceMatch, ...]]:
        goal = self.goal
        if (isinstance(goal, (BlockFaceGoal, BlockInteractionGoal, BlockPlacementGoal))
                and (edge_pose or traversal_only is not None and traversal_only(cell, eye))):
            return False, ()
        if edge_pose:
            assert eye is not None
            if isinstance(goal, FootGoal):
                return False, ()
        if isinstance(goal, FootGoal):
            return cell == goal.position, ()
        if isinstance(goal, BoxGoal):
            return not edge_pose and goal._distance_squared(cell) == 0, ()
        if isinstance(goal, XZGoal):
            return (cell[0], cell[2]) == goal.position, ()
        if isinstance(goal, NearXZGoal):
            return goal._contains_column((cell[0], cell[2])), ()
        if isinstance(goal, YGoal):
            return cell[1] == goal.y, ()
        if isinstance(goal, (NearGoal, EntityNearGoal)):
            if self.point is None:
                return None, ()
            center = feet if feet is not None else (cell[0] + 0.5, cell[1], cell[2] + 0.5)
            return math.dist(center, self.point) <= goal.radius, ()
        if isinstance(goal, BlockFaceGoal):
            delta = tuple(a - b for a, b in zip(cell, goal.position))
            face = _HORIZONTAL_FACES.get(delta)
            if face is None:
                return False, ()
            exists = self.block_exists if edited_blocks is None else _block_exists(edited_blocks, goal.position)
            if exists is False:
                return False, ()
            if exists is None:
                return None, ()
            return True, (BlockFaceMatch(goal.position, face),)
        if isinstance(goal, EntityVisibilityGoal):
            if self.visibility_probe is None or (visibility_standing is not None and not visibility_standing()):
                return None, ()
            if eye is None:
                x, y, z = cell
                head = (x + 0.5, y + _STANDING_HEAD_HEIGHT, z + 0.5)
            else:
                # The synchronized input origin is 1.62 blocks above the feet.
                x, y, z = eye
                head = (x, y - 1.62 + _STANDING_HEAD_HEIGHT, z)
            return self.visibility_probe(head, None if edited_blocks is None else edited_blocks._outline_at), ()
        if isinstance(goal, (BlockInteractionGoal, BlockPlacementGoal)):
            probe = self.interaction_probe if edited_blocks is None else _interaction_probe(goal, edited_blocks)
            if probe is None:
                return False, ()
            x, y, z = cell
            if isinstance(goal, BlockPlacementGoal) and goal.destination in (cell, (x, y + 1, z)):
                return False, ()
            stance = (interaction_stance(cell)
                      if isinstance(goal, BlockInteractionGoal) and interaction_stance is not None else True)
            if stance is False:
                return False, ()
            hit = probe(eye if eye is not None else (x + 0.5, y + 1.62, z + 0.5))
            if hit.status == "hit":
                if stance is None:
                    return None, ()
                assert hit.position is not None and hit.face is not None and hit.click_pos is not None
                if isinstance(goal, BlockPlacementGoal):
                    return True, (BlockPlacementMatch(hit.position, hit.face, hit.click_pos, goal.destination),)
                return True, (BlockInteractionMatch(hit.position, hit.face, hit.click_pos),)
            return (None if hit.status == "unknown" else False), ()

        children = self.children if self._children_by_cell is None else self._children_by_cell.get(cell, ())
        values = []
        for child in children:
            value = child.check(cell, eye=eye, visibility_standing=visibility_standing,
                                edited_blocks=edited_blocks, interaction_stance=interaction_stance,
                                edge_pose=edge_pose, feet=feet, traversal_only=traversal_only)
            if isinstance(goal, AllGoal) and value[0] is False:
                return False, ()
            values.append(value)
        if isinstance(goal, AllGoal):
            fulfilled = all(value is True for value, _ in values)
        else:
            fulfilled = any(value is True for value, _ in values)
        if fulfilled:
            return True, tuple(match for value, matches in values if value is True for match in matches)
        return (None if any(value is None for value, _ in values) else False), ()


@dataclass(frozen=True, slots=True)
class _GoalBounds:
    """Separate window admission from admissible search hints.

    A required foot or face constraint can tighten cost estimates without
    excluding a window or committing to an interaction face.
    """

    goal_xz: tuple[int, int] | None
    face_cells: tuple[Cell, ...]
    near_bound: NearXZGoal | None
    children: tuple["_GoalBounds", ...] = ()
    require_all: bool = False
    heights: tuple[int, int] | None = None
    # Inclusive horizontal enclosure. The actual matcher still checks
    # height, radius and live stance at each candidate.
    columns: tuple[int, int, int, int] | None = None

    @classmethod
    def resolve(cls, graph, state):
        while len(state.children) == 1:
            state = state.children[0]
        destination = state.goal
        if state.children:
            # Simplify only the estimate. Keep group admission separate
            # even when just one child supplies a useful bound.
            require_all = isinstance(destination, AllGoal)
            zero = cls(None, (), None)
            bounds = {}
            for child in state.children:
                bound = cls.resolve(graph, child)
                if bound == zero:
                    if not require_all:
                        return zero
                    continue
                if bound.children and bound.require_all == require_all:
                    bounds.update(dict.fromkeys(bound.children))
                else:
                    bounds[bound] = None
            return cls(None, (), None, tuple(bounds), require_all) if bounds else zero
        point = state.point
        if isinstance(destination, FootGoal):
            goal_xz = (destination.position[0], destination.position[2])
        elif isinstance(destination, XZGoal):
            goal_xz = destination.position
        else:
            goal_xz = None
        # A face goal can match any of the four exact horizontal foot cells.
        # Their geometry and availability are still checked by the goal and
        # edges, including after permitted edits. Do not pick a single face.
        face_cells = tuple(_block_face_cells(destination.position)) if isinstance(destination, BlockFaceGoal) else ()
        # An XZ radius always matches integer columns, regardless of
        # which moves are permitted on the way to the goal.
        near_bound = destination if isinstance(destination, NearXZGoal) else None
        if (isinstance(destination, (NearGoal, EntityNearGoal)) and point is not None
                and graph.rules.max_digs == graph.rules.max_placements == 0
                and (isinstance(destination, NearGoal) or not graph.allow_water)):
            # Enclose fractional targets and edge poses. Water crossings
            # pay by span, so the same per-column bound holds on both shores.
            near_bound = NearXZGoal((math.floor(point[0]), math.floor(point[2])), math.ceil(destination.radius))
        columns = None
        if isinstance(destination, BoxGoal):
            x, _, z = destination.lower
            high_x, _, high_z = destination.upper
            columns = (x, high_x, z, high_z)
        elif isinstance(destination, BlockInteractionGoal):
            # The ray may touch an overhang in a neighboring voxel. Allow
            # that extra block and an off-center eye anywhere in the cell.
            x, _, z = destination.position
            columns = cls._radius_columns(x, z, math.floor(destination.max_distance) + 2)
        elif isinstance(destination, BlockPlacementGoal):
            # Every valid support is a full cube. Its clicked face belongs
            # to the boundary of the destination, whichever side is used.
            x, _, z = destination.destination
            reach = _placement_reach(destination, graph.blocks)
            columns = cls._radius_columns(x, z, math.floor(reach) + 1)
        elif near_bound is not None:
            columns = cls._radius_columns(*near_bound.position, math.floor(near_bound.radius))
        return cls(goal_xz, face_cells, near_bound, heights=state.cell_heights(), columns=columns)

    def _horizontal_extent(self):
        """Enclose all matching columns, without choosing one alternative."""
        if self.goal_xz is not None:
            x, z = self.goal_xz
            return x, x, z, z
        if not self.children:
            return self.columns
        bounds = [child._horizontal_extent() for child in self.children]
        if not self.require_all and None in bounds:
            return None
        constrained = [box for box in bounds if box is not None]
        if not constrained:
            return None
        lower, upper = (max, min) if self.require_all else (min, max)
        left, right, near, far = zip(*constrained, strict=True)
        return lower(left), upper(right), lower(near), upper(far)

    @staticmethod
    def _radius_columns(x, z, extent):
        return x - extent, x + extent, z - extent, z + extent

    def axial_exits(self, origin, radius):
        """Rank cardinal exits by distance to the nearest target extent."""
        bounds = self._horizontal_extent()
        if bounds is None or bounds[0] > bounds[1] or bounds[2] > bounds[3]:
            return ()
        x, _, z = origin
        left, right, near, far = bounds
        distances = ((left - x, (1, 0)), (x - right, (-1, 0)),
                     (near - z, (0, 1)), (z - far, (0, -1)))
        return tuple(axis for distance, axis in sorted(distances, key=lambda item: -item[0])
                     if distance > radius)

    def estimate_for(self, graph, search_graph, moves, prices, *, has_entry):
        up, down, walk = prices.up, prices.down, prices.walk
        # Bound horizontal travel with the cheapest cost per block in this search.
        # A level-only search cannot traverse a rung or spend cheaper
        # ascent/descent costs. Include only moves that fit the height range.
        span = graph._max_y - graph._min_y
        column_unit = cost_per_block = min(cost / stride for dy, stride, cost in moves if abs(dy) <= span)
        ladders = not prices.ordinary and graph.allow_ladder and graph.allow_vertical and span > 0
        if search_graph._parkour_chains is not None:
            if graph.allow_short_descent or has_entry:
                cost_per_block = min(cost_per_block, (down + walk) / 2)
        elif ladders:
            cost_per_block = min(cost_per_block, up / _LADDER_STRIDE, down / _LADDER_STRIDE)
        # Chebyshev displacement is bounded by the stride of each move,
        # including diagonal entries and side ladder approaches.
        if ladders:
            column_unit = min(column_unit, up / _LADDER_STRIDE, down / _LADDER_STRIDE)

        return self._estimate(cost_per_block, column_unit, up, down, graph.rules._ordinary_steps_only)

    def _pricing_bound(self):
        """An exact stand can dominate the horizontal bounds of its clicks."""
        if not self.require_all:
            return self
        stand = next((child for child in self.children if child.goal_xz is not None), None)
        if stand is None:
            return self
        x, z = stand.goal_xz
        for child in self.children:
            if child is stand:
                continue
            if child.columns is None or child.near_bound is not None or child.heights is not None:
                return self
            left, right, near, far = child.columns
            if not (left <= x <= right and near <= z <= far):
                return self
        # Distance to an enclosing box never exceeds distance to the stand
        # at the same per-block price. Keep admission and ray checks intact.
        return stand

    def _estimate(self, cost_per_block, column_unit, up, down, ordinary):
        if self.children:
            # Alternatives need just one child. Conjuncts share movement,
            # so summing their individual lower bounds could overestimate.
            combine = max if self.require_all else min
            # Exact columns at the same height share the vertical bound.
            # Both min and max commute with max(horizontal, vertical).
            # Compare integer distances before applying the rational price.
            groups = {}
            estimates = []
            for branch in self.children:
                child = branch._pricing_bound()
                if child.goal_xz is not None:
                    groups.setdefault(child.heights, []).append(child)
                else:
                    estimates.append(child._estimate(cost_per_block, column_unit, up, down, ordinary))
            for heights, group in groups.items():
                if len(group) == 1:
                    estimates.append(group[0]._estimate(cost_per_block, column_unit, up, down, ordinary))
                    continue

                def horizontal(cell, targets=tuple(item.goal_xz for item in group)):
                    x, _, z = cell
                    return cost_per_block * combine(abs(x - a) + abs(z - b) for a, b in targets)

                estimates.append(self._with_height(horizontal, heights, up, down))
            if len(estimates) == 1:
                return estimates[0]
            return lambda cell: combine(estimate(cell) for estimate in estimates)

        goal_xz, columns, face_cells = self.goal_xz, self.columns, self.face_cells

        def lower_bound(cell):
            if columns is not None:
                left, right, near, far = columns
                dx = max(left - cell[0], 0, cell[0] - right)
                dz = max(near - cell[2], 0, cell[2] - far)
                if self.near_bound is None:
                    # Minimum of the existing exact-column estimates over
                    # every column in the box, without enumerating its area.
                    return cost_per_block * (dx + dz)
                return column_unit * (dx + dz if ordinary else max(dx, dz))
            if face_cells:
                return column_unit * min(max(abs(cell[0] - x), abs(cell[2] - z))
                                         for x, _, z in face_cells)
            if goal_xz is None:
                return 0
            return cost_per_block * (abs(cell[0] - goal_xz[0]) + abs(cell[2] - goal_xz[1]))

        return self._with_height(lower_bound, self.heights, up, down)

    @staticmethod
    def _with_height(lower_bound, heights, up, down):
        if heights is None:
            return lower_bound
        low, high = heights

        def directed_bound(cell):
            # Steps, ladders and multi-block drops pay at least the directed
            # rate per level. The same edge can also advance horizontally.
            horizontal = lower_bound(cell)
            y = cell[1]
            if y < low:
                return max(horizontal, (low - y) * up)
            if y > high:
                return max(horizontal, (y - high) * down)
            return horizontal

        return directed_bound


class PlacementProbe:
    """One search's observed placement cells, shared by all passes and rechecks."""

    def __init__(self, observe: Callable[[], Iterable[Box]]):
        self._observe = observe
        self._boxes = None
        self._checked: dict[Cell, bool] = {}

    def __call__(self, position: Cell) -> bool:
        if position not in self._checked:
            if self._boxes is None:
                self._boxes = tuple(self._observe())
            self._checked[position] = _placement_blocked(position, self._boxes)
        return self._checked[position]

    def current(self) -> bool:
        if not self._checked:
            return True
        boxes = tuple(self._observe())
        if boxes == self._boxes:
            return True
        if any(_placement_blocked(cell, boxes) != value for cell, value in self._checked.items()):
            return False
        self._boxes = boxes
        return True


def _placement_blocked(position: Cell, boxes: Iterable[Box]) -> bool:
    return any(
        all(lo < cell + 1 and cell < hi for cell, lo, hi in zip(position, low, high, strict=True))
        for low, high in boxes
    )


def _tower_column(blocks, source: Cell, *, placed: bool = False) -> bool | None:
    x, y, z = source
    destination = (blocks._dry_full_support(source, ordinary_friction=True) if placed
                   else blocks.terrain.stance_clearance(source))
    required = (blocks._dry_full_support((x, y - 1, z), ordinary_friction=True),
                destination, *(blocks.terrain.stance_clearance((x, height, z)) for height in range(y + 1, y + 4)))
    return _terrain_verdict(required)


def _tower_top_probe(blocks, source: Cell):
    x, y, z = source
    support = (x, y - 1, z)
    reach = blocks.ordinary_placement_selection_range if blocks._survival_touch else _ORDINARY_MINING_REACH
    return _interaction_face_probe(blocks, support, reach, blocks._outline_at, face=1, use_block=True)


def _interaction_face_probe(blocks, position, max_distance, outline_at, *, face=None, track_terrain=False,
                            use_block=False, center_faces=None):
    def prepare():
        check_use = use_block and blocks._survival_touch
        limit = min(max_distance, blocks.ordinary_block_use_selection_range) if check_use else max_distance
        probe = _block_interaction_probe(position, dimension_id=blocks.dimension_id, max_distance=limit,
                                         outline_at=outline_at, required_face=face, reject_pinched_edge=True,
                                         center_faces=center_faces)
        if not check_use:
            return probe
        miss = BlockRaycastResult("miss", blocks.dimension_id)
        return lambda eye: probe(eye) if blocks._use_position_in_range(eye, position) else miss

    if not track_terrain:
        return prepare()
    with blocks._track_missing_sections() as target_missing:
        probe = prepare()

    @cache
    def sample(eye):
        with blocks._track_missing_sections() as ray_missing:
            hit = probe(eye)
        return hit, target_missing | ray_missing if hit.status == "unknown" else ()

    def trace(eye):
        hit, missing = sample(eye)
        if missing:
            blocks._record_missing_sections(missing)
        return hit

    return trace


def _placement_reach(goal, blocks):
    return blocks.ordinary_placement_selection_range if goal.max_distance is None else goal.max_distance


def _placement_anchors(goal, blocks, *, track_terrain=False):
    """Enumerate potential supports without constructing ray probes."""
    x, y, z = goal.destination
    for face, (dx, dy, dz) in FACE_OFFSETS.items():
        if goal.center_faces is not None and face not in goal.center_faces:
            continue
        support = (x - dx, y - dy, z - dz)
        with blocks._track_missing_sections() if track_terrain else nullcontext(frozenset()) as support_missing:
            supported = blocks._placement_support(support)
        if supported is False:
            continue
        yield face, support, supported, support_missing


def _standing_placement_ray(goal: BlockPlacementGoal, blocks) -> BlockRaycastResult:
    feet = blocks.movement.nearby_origin
    if feet is None or blocks._closed:
        return BlockRaycastResult("unknown", blocks.dimension_id)
    x, y, z = feet
    w = _PLAYER_HALF_WIDTH
    body = ((x - w, y, z - w), (x + w, y + _PLAYER_HEIGHT, z + w))
    if not _placement_blocked(goal.destination, (body,)):
        probe = _block_placement_probe(goal, blocks)
        if probe is not None:
            return probe(blocks.movement.input_position)
    return BlockRaycastResult("miss", blocks.dimension_id)


def _block_placement_probe(goal: BlockPlacementGoal, blocks, *, track_terrain=False) -> Callable[[Point], BlockRaycastResult] | None:
    dimension = blocks.dimension_id
    miss = BlockRaycastResult("miss", dimension)
    unknown = BlockRaycastResult("unknown", dimension)
    with blocks._track_missing_sections() if track_terrain else nullcontext(frozenset()) as destination_missing:
        layers = tuple(blocks.observed_block(goal.destination, layer=layer) for layer in (0, 1))
    if any(block is not None and block.is_air is False for block in layers):
        return None
    destination_known = all(block is not None and block.is_air is True for block in layers)

    max_distance = _placement_reach(goal, blocks)
    candidates = []
    for face, support, supported, support_missing in _placement_anchors(goal, blocks, track_terrain=track_terrain):
        confirmed = destination_known and supported is True
        outline_at = blocks._outline_at
        if not confirmed:
            # Test feasibility under the missing observations a placement would require.
            def outline_at(position, support=support, supported=supported):
                if position == goal.destination and not destination_known:
                    return (), False
                if position == support and supported is None:
                    return _UNIT_BOX, False
                return blocks._outline_at(position)
        probe = _interaction_face_probe(blocks, support, max_distance, outline_at, face=face, use_block=True,
                                        track_terrain=track_terrain, center_faces=goal.center_faces)
        candidates.append((confirmed, probe, destination_missing | support_missing))

    if not candidates:
        return None

    def trace(eye):
        unresolved = False
        for confirmed, probe, missing in candidates:
            hit = probe(eye)
            if hit.status == "hit" and confirmed:
                return hit
            if missing and hit.status != "miss":
                blocks._record_missing_sections(missing)
            unresolved |= hit.status != "miss"
        return unknown if unresolved else miss

    return trace


def _entity_visibility_probe(
    goal: EntityVisibilityGoal, point: Point, blocks, budget: _VisibilityScanBudget,
) -> Callable[[Point, _OutlineAt | None], bool | None]:
    dimension = blocks.dimension_id
    outline_at = blocks._outline_at
    target = tuple(map(Fraction, point))
    range_squared = Fraction(goal.max_distance) ** 2

    def visible(eye: Point, edited_outline: _OutlineAt | None) -> bool | None:
        origin = tuple(map(Fraction, eye))
        direction = tuple(end - start for end, start in zip(target, origin, strict=True))
        length_squared = sum(value * value for value in direction)
        if length_squared > range_squared:
            return False
        hit = _trace_blocks(origin, direction, dimension, goal.max_distance, edited_outline or outline_at,
                            direction_length_squared=length_squared, stop_at_point=True, any_known_hit=True,
                            visit_cell=budget.visit_cell)
        budget.check_deadline()
        return None if hit.status == "unknown" else hit.status == "miss"

    return visible


def _block_exists(blocks, position: Cell) -> bool | None:
    block = blocks.observed_block(position)
    return None if block is None or block.is_air is None else not block.is_air


def _interaction_probe(goal: BlockInteractionGoal | BlockPlacementGoal, blocks, *, track_terrain=False
                       ) -> Callable[[Point], BlockRaycastResult] | None:
    if isinstance(goal, BlockPlacementGoal):
        return _block_placement_probe(goal, blocks, track_terrain=track_terrain)
    return _interaction_face_probe(blocks, goal.position, goal.max_distance, blocks._outline_at,
                                   track_terrain=track_terrain, use_block=goal.use_block, center_faces=goal.center_faces)


def _resolve_goal(
    goal: NavigationGoal, blocks, entity_feet: Callable[[EntityNearGoal | EntityVisibilityGoal], Point | None],
    visibility_budget: _VisibilityScanBudget | None, *, track_terrain=False,
) -> _GoalState:
    if isinstance(goal, BlockFaceGoal):
        return _GoalState(goal, block_exists=_block_exists(blocks, goal.position))
    if isinstance(goal, (BlockInteractionGoal, BlockPlacementGoal)):
        return _GoalState(goal, interaction_probe=_interaction_probe(goal, blocks, track_terrain=track_terrain))
    if isinstance(goal, NearGoal):
        return _GoalState(goal, point=goal.position)
    if isinstance(goal, EntityNearGoal):
        return _GoalState(goal, point=entity_feet(goal))
    if isinstance(goal, EntityVisibilityGoal):
        feet = entity_feet(goal)
        if feet is not None:
            point = tuple(value + offset for value, offset in zip(feet, goal.aim_offset, strict=True))
            if all(map(math.isfinite, point)):
                # Between search slices only moving points are compared. No ray is evaluated.
                probe = (None if visibility_budget is None else
                         _entity_visibility_probe(goal, point, blocks, visibility_budget))
                return _GoalState(goal, point=point, visibility_probe=probe)
    if isinstance(goal, (AnyGoal, AllGoal)):
        children = tuple(_resolve_goal(child, blocks, entity_feet, visibility_budget, track_terrain=track_terrain)
                         for child in goal.goals)
        if isinstance(goal, AllGoal):
            # Resolve the check order once. Cell predicates produce no matches,
            # so they can reject a stance before rays without reordering hits.
            children = tuple(sorted(children, key=lambda child: not _matches_by_cell(child.goal)))
        return _GoalState(goal, children=children)
    return _GoalState(goal)


def _is_gap_jump(source: Cell, landing: Cell) -> bool:
    dx, dz = abs(landing[0] - source[0]), abs(landing[2] - source[2])
    return source[1] == landing[1] and (dx, dz) in ((2, 0), (0, 2))


def _is_lower_slab_lane(source: Cell, destination: Cell) -> bool:
    dx, dz = abs(destination[0] - source[0]), abs(destination[2] - source[2])
    return destination[1] == source[1] and (dx == 0 or dz == 0) and dx + dz in _LOWER_SLAB_STRIDES


def _water_crossing_span(source: Cell, landing: Cell) -> int | None:
    dx, dz = abs(landing[0] - source[0]), abs(landing[2] - source[2])
    span = dx + dz
    if landing[1] == source[1] and (dx == 0 or dz == 0 or min(dx, dz) >= _ICE_TURN_LEG) and span >= 4:
        return span
    return None


def _is_ladder_climb(source: Cell, landing: Cell) -> bool:
    dx, dz = landing[0] - source[0], landing[2] - source[2]
    return landing[1] > source[1] and (abs(dx), abs(dz)) in ((_LADDER_STRIDE, 0), (0, _LADDER_STRIDE))


@dataclass(frozen=True, slots=True)
class _LadderDescent:
    rung_x: int
    rung_z: int
    dx: int
    dz: int

    def at(self, step: int, y: int) -> Cell:
        return self.rung_x + step * self.dx, y, self.rung_z + step * self.dz

    def offsets(self, x: float, z: float) -> tuple[float, float]:
        """Measure across the rung center and forward from its exposed edge."""
        x -= self.rung_x + 0.5
        z -= self.rung_z + 0.5
        return x * self.dz - z * self.dx, 0.5 + (x * self.dx + z * self.dz)


def _ladder_descent_geometry(source: Cell, landing: Cell) -> _LadderDescent | None:
    dx, dz = source[0] - landing[0], source[2] - landing[2]
    if (source[1] <= landing[1]
            or (abs(dx), abs(dz)) not in ((_LADDER_STRIDE, 0), (0, _LADDER_STRIDE))):
        return None
    dx, dz = dx // _LADDER_STRIDE, dz // _LADDER_STRIDE
    return _LadderDescent(source[0] - dx, source[2] - dz, dx, dz)


@dataclass(frozen=True, slots=True)
class _LadderPlatform:
    lower: Cell
    upper: Cell
    ladder: _LadderDescent

    @property
    def hatch(self) -> Cell:
        return self.ladder.at(0, self.upper[1] - 1)

    @property
    def exit_yaw(self) -> float:
        x, _, z = self.hatch
        return math.degrees(math.atan2(x - self.upper[0], self.upper[2] - z))


def _ladder_platform_geometry(source: Cell, destination: Cell) -> _LadderPlatform | None:
    lower, upper = (source, destination) if source[1] < destination[1] else (destination, source)
    dx, dz = upper[0] - lower[0], upper[2] - lower[2]
    if upper[1] - lower[1] < 2 or sorted((abs(dx), abs(dz))) != [1, _LADDER_APPROACH]:
        return None
    dx, dz = (dx if abs(dx) == _LADDER_APPROACH else 0), (dz if abs(dz) == _LADDER_APPROACH else 0)
    return _LadderPlatform(lower, upper, _LadderDescent(lower[0] + dx, lower[2] + dz,
                                                       dx // _LADDER_APPROACH, dz // _LADDER_APPROACH))


def _ladder_platform_jump(model: PlayerSimulationState, landing: Cell, *, launch: bool) -> bool | None:
    for frame in range(14):
        model = simulate_player_step(model, PlayerSimulationControls(forward=.65, jump=launch and frame == 0))
        if model is None:
            return None
        if model.on_ground:
            if tuple(map(math.floor, model.feet_position)) == landing:
                return True
            if model.feet_position[1] < landing[1]:
                return False
    return False


def _block_face_cells(position: Cell):
    x, y, z = position
    for dx, dz in _HORIZONTAL_STEPS:
        yield x + dx, y, z + dz
