"""Immutable goals and bounded planning over observed standing positions."""

from collections import Counter
from collections.abc import Callable, Generator, Iterable
from contextlib import nullcontext
from copy import copy
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cache
from heapq import heappop, heappush
from itertools import pairwise
import math
import re
from typing import Literal
from uuid import UUID

from .stair_motion import (
    _footprint, is_stair_ascent, stair_edge, tread_direct, tread_footing, tread_kind, tread_stance,
    traversal_footing, traversal_stance, traversal_sweep,
)
from .simulation import (
    PlayerSimulationControls, PlayerSimulationState, _GROUND_FRICTION, _JUMP_BOOST_PER_LEVEL, _JUMP_TAKEOFF_SPEED,
    _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _OrdinaryEdge, _capture_terrain, _collision_pose, _feet_support, _jump_step,
    _manual_acceleration, _ordinary_launch_pose, _ordinary_step_edge, simulate_player_step,
)
from .block_raycast import (
    BlockRaycastResult, OutlineObservation, _UNIT_BOX, _block_interaction_probe, _trace_blocks, _validate_distance,
    trace_mining_face,
)
from .blocks import (
    FACE_OFFSETS, BlockObservation, BlockUpdate, Blocks, BlockState, BlockStateObservation, _RoofedWaterShore, _WadingShore,
    _ORDINARY_MINING_REACH,
)
from .entity_cursor import Box
from .passages import _direct_passage_target, _fence_gate, _passage_hit, _read_passage


Cell = tuple[int, int, int]
Point = tuple[float, float, float]
type _OutlineAt = Callable[[Cell], OutlineObservation]
_STANDING_HEAD_HEIGHT = 1.52
_HORIZONTAL_STEPS = ((0, 1), (1, 0), (0, -1), (-1, 0))
_ENTRY_STEPS = _HORIZONTAL_STEPS + ((1, 1), (1, -1), (-1, 1), (-1, -1))
_HORIZONTAL_FACES = {offset: face for face, offset in FACE_OFFSETS.items() if offset[1] == 0}
_STONE_DROP_HEIGHTS = (2, 3)
_LADDER_APPROACH = 2
_LADDER_STRIDE = _LADDER_APPROACH + 1
_LOWER_SLAB_STRIDES = (4, 3, 5)
_WATER_SHORT_SPAN = 6
_WATER_SPANS = (_WATER_SHORT_SPAN, 7, 8)
_PARKOUR_STRIDE = 6


def _finish_navigation_search[T](steps: Generator[int, None, T]) -> T:
    try:
        next(steps)
    except StopIteration as done:
        return done.value
    steps.close()
    raise AssertionError("synchronous navigation search suspended")


def _vertical_control_frames(height: int) -> int:
    feet, rise = 0., _JUMP_TAKEOFF_SPEED if height > 0 else 0.
    frames = 0
    while abs(feet) < 1.:
        feet, rise = _jump_step(feet, float(min(0, height)), rise)
        frames += 1
    # The ordinary transition needs a stable ground stance before it can feed a new leg.
    return frames + 2


_SPRINT_FRAMES_PER_BLOCK = math.ceil((1 - _GROUND_FRICTION) / _manual_acceleration(.13, True, True))
_PARKOUR_VERTICAL_COST = {height: 1 + Fraction(_vertical_control_frames(height), _SPRINT_FRAMES_PER_BLOCK)
                          for height in (-1, 1)}


def _cell(position) -> Cell:
    values = tuple(position)
    if len(values) != 3 or any(not isinstance(value, int) for value in values):
        raise ValueError("expected three integer block coordinates")
    return values


def _xz_cell(position) -> tuple[int, int]:
    values = tuple(position)
    if len(values) != 2 or any(not isinstance(value, int) for value in values):
        raise ValueError("expected two integer block coordinates")
    return values


def _radius(value) -> float:
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("radius must be finite and nonnegative")
    return value


def _block_name(name: str) -> str:
    if not isinstance(name, str):
        raise TypeError("expected a block name")
    qualified = name if ":" in name else f"minecraft:{name}"
    if re.fullmatch(r"[a-z0-9_.-]+:[a-z0-9_./-]+", qualified) is None:
        raise ValueError("expected a valid block name")
    return qualified


def _navigation_dimension_id(dimension: int | str) -> int:
    if isinstance(dimension, str):
        dimensions = {"minecraft:overworld": 0, "minecraft:nether": 1, "minecraft:the_nether": 1,
                      "minecraft:the_end": 2}
        name = dimension if ":" in dimension else f"minecraft:{dimension}"
        if name in dimensions:
            return dimensions[name]
        raise ValueError("expected a known dimension name or a dimension ID")
    if type(dimension) is not int:
        raise TypeError("expected a dimension name or an integer dimension ID")
    if dimension < 0:
        raise ValueError("dimension ID must be nonnegative")
    return dimension


def _permission_cell(position) -> Cell:
    cell = _cell(position)
    if any(type(value) is not int for value in cell):
        raise ValueError("expected three integer block coordinates")
    return cell


@dataclass(frozen=True, slots=True)
class BlockRef:
    """Persistent block coordinates in a named or numeric world dimension.

    The stored dimension is the numeric ID. Identify a wooden door by its
    lower half and a fence gate by its own cell.
    """

    dimension: int | str
    pos: Cell

    def __post_init__(self):
        object.__setattr__(self, "dimension", _navigation_dimension_id(self.dimension))
        object.__setattr__(self, "pos", _permission_cell(self.pos))


type _PermissionBlock = Cell | BlockRef


def _permission_block(position) -> _PermissionBlock:
    return position if isinstance(position, BlockRef) else _permission_cell(position)


@dataclass(frozen=True, slots=True)
class FootGoal:
    """Stand at the center of a specified feet block."""

    position: Cell

    def __post_init__(self):
        object.__setattr__(self, "position", _cell(self.position))


@dataclass(frozen=True, slots=True)
class XZGoal:
    """Stand in the specified feet column at any height."""

    position: tuple[int, int]

    def __post_init__(self):
        object.__setattr__(self, "position", _xz_cell(self.position))


@dataclass(frozen=True, slots=True)
class NearXZGoal:
    """Stand within a horizontal radius of the specified feet column."""

    position: tuple[int, int]
    radius: float

    def __post_init__(self):
        object.__setattr__(self, "position", _xz_cell(self.position))
        object.__setattr__(self, "radius", _radius(self.radius))

    def _contains_column(self, column: tuple[int, int]) -> bool:
        dx, dz = column[0] - self.position[0], column[1] - self.position[1]
        # Feet blocks have integer coordinates. An exact squared bound
        # preserves the inclusive comparison for all finite radii.
        numerator, denominator = self.radius.as_integer_ratio()
        return dx * dx + dz * dz <= numerator**2 // denominator**2


@dataclass(frozen=True, slots=True)
class YGoal:
    """Stand at the specified feet block height in any column."""

    y: int

    def __post_init__(self):
        if not isinstance(self.y, int):
            raise ValueError("expected an integer feet block height")


@dataclass(frozen=True, slots=True)
class NearGoal:
    """Stand within a three-dimensional radius of a world point."""

    position: Point
    radius: float

    def __post_init__(self):
        position = tuple(map(float, self.position))
        if len(position) != 3 or not all(map(math.isfinite, position)):
            raise ValueError("expected three finite world coordinates")
        object.__setattr__(self, "position", position)
        object.__setattr__(self, "radius", _radius(self.radius))


@dataclass(frozen=True, slots=True)
class BlockFaceGoal:
    """Stand beside a horizontal face of an observed, nonair block."""

    position: Cell

    def __post_init__(self):
        object.__setattr__(self, "position", _cell(self.position))


@dataclass(frozen=True, slots=True)
class BlockInteractionGoal:
    """Stand where a supported face sample first hits the requested block in range."""

    position: Cell
    max_distance: float = 5.0
    use_block: bool = False

    def __post_init__(self):
        object.__setattr__(self, "position", _cell(self.position))
        distance = float(self.max_distance)
        _validate_distance(distance)
        object.__setattr__(self, "max_distance", distance)


@dataclass(frozen=True, slots=True)
class BlockPlacementGoal:
    """Stand where a clear ray hits a full cube's face adjoining the air destination."""

    destination: Cell
    max_distance: float | None = None

    def __post_init__(self):
        object.__setattr__(self, "destination", _cell(self.destination))
        if self.max_distance is not None:
            distance = float(self.max_distance)
            _validate_distance(distance)
            object.__setattr__(self, "max_distance", distance)


@dataclass(frozen=True, slots=True)
class EntityNearGoal:
    """Stand near a player or ordinary villager by unique ID, optionally verifying identity."""

    entity_id: int
    radius: float
    expected_actor_type: str | None = field(default=None, kw_only=True)
    expected_player_uuid: str | UUID | None = field(default=None, kw_only=True)

    def __post_init__(self):
        if not isinstance(self.entity_id, int) or self.entity_id == 0:
            raise ValueError("expected a nonzero actor unique ID")
        object.__setattr__(self, "radius", _radius(self.radius))
        actor_type = self.expected_actor_type
        if actor_type is not None and (not isinstance(actor_type, str) or not actor_type.strip()):
            raise ValueError("expected a nonempty actor type")
        player_uuid = self.expected_player_uuid
        if player_uuid is not None:
            if isinstance(player_uuid, str):
                player_uuid = UUID(player_uuid)
            if not isinstance(player_uuid, UUID) or not player_uuid.int:
                raise ValueError("expected a nonzero player UUID")
            object.__setattr__(self, "expected_player_uuid", str(player_uuid))

    @property
    def _checks_identity(self) -> bool:
        return self.expected_actor_type is not None or self.expected_player_uuid is not None


@dataclass(frozen=True, slots=True)
class EntityVisibilityGoal:
    """Stand within range of a feet-relative aim point with a clear block ray."""

    entity_id: int
    aim_offset: Point = field(kw_only=True)
    max_distance: float = field(kw_only=True)

    def __post_init__(self):
        if not isinstance(self.entity_id, int) or self.entity_id == 0:
            raise ValueError("expected a nonzero actor unique ID")
        offset = tuple(map(float, self.aim_offset))
        if len(offset) != 3 or not all(map(math.isfinite, offset)):
            raise ValueError("aim_offset must contain three finite world-axis coordinates")
        distance = float(self.max_distance)
        _validate_distance(distance)
        object.__setattr__(self, "aim_offset", offset)
        object.__setattr__(self, "max_distance", distance)


@dataclass(frozen=True, slots=True)
class AnyGoal:
    """Stand at a position satisfying at least one of the supplied goals."""

    goals: "tuple[NavigationGoal, ...]"

    def __post_init__(self):
        object.__setattr__(self, "goals", _goal_group(self.goals))


@dataclass(frozen=True, slots=True)
class AllGoal:
    """Stand at one position satisfying every supplied goal."""

    goals: "tuple[NavigationGoal, ...]"

    def __post_init__(self):
        object.__setattr__(self, "goals", _goal_group(self.goals))


type NavigationGoal = (
    FootGoal | XZGoal | NearXZGoal | YGoal | NearGoal | BlockFaceGoal | BlockInteractionGoal |
    BlockPlacementGoal | EntityNearGoal | EntityVisibilityGoal | AnyGoal | AllGoal
)


def _goal_group(values):
    values = tuple(values)
    if not values:
        raise ValueError("a composite goal needs at least one child")
    for value in values:
        _require_goal(value)
    return values


def _singleton_goal(goal: NavigationGoal) -> NavigationGoal:
    while isinstance(goal, (AllGoal, AnyGoal)) and len(goal.goals) == 1:
        goal = goal.goals[0]
    return goal


def _require_goal(goal) -> None:
    if not isinstance(goal, NavigationGoal.__value__):
        raise TypeError("expected a navigation goal")


@dataclass(frozen=True, slots=True)
class NavigationCosts:
    """Positive costs for directed standing steps and authorized edits.

    A gap jump costs two walks. A stone ledge drop costs one downward step per block.
    A ladder traversal costs one upward or downward step per rung.
    A water crossing costs one walk per column of horizontal displacement.
    """

    walk: float = 1.0
    up: float = 1.0
    down: float = 1.0
    dig: float = 8.0
    place: float = 4.0

    def __post_init__(self):
        for name in ("walk", "up", "down", "dig", "place"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0:
                raise ValueError("navigation costs must be positive and finite")
            object.__setattr__(self, name, value)


@dataclass(frozen=True, slots=True)
class NavigationRegion:
    """Static spherical estimate of an ordinary path's centerline exposure.

    A hard region excludes intersecting route edges. A soft region adds its
    nonnegative cost once for each intersecting edge. Not a collision shape
    or a guarantee of physical clearance from a moving entity.
    """

    center: Point
    radius: float
    extra_cost: float = 0.
    forbidden: bool = False
    dimension: int | str | None = None

    def __post_init__(self):
        values = tuple(self.center)
        if len(values) != 3 or any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            raise ValueError("region center must contain three finite coordinates")
        object.__setattr__(self, "center", tuple(map(float, values)))
        for name in ("radius", "extra_cost"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"region {name} must be finite and nonnegative")
            object.__setattr__(self, name, float(value))
        if type(self.forbidden) is not bool:
            raise TypeError("expected region forbidden to be a bool")
        if self.dimension is not None:
            object.__setattr__(self, "dimension", _navigation_dimension_id(self.dimension))

    def _intersects(self, source: Point, destination: Point) -> bool:
        delta = tuple(v - u for u, v in zip(source, destination, strict=True))
        length2 = sum(v * v for v in delta)
        t = (0. if length2 == 0. else max(0., min(1.,
             sum((p - u) * v for p, u, v in zip(self.center, source, delta, strict=True)) / length2)))
        nearest = tuple(u + t * v for u, v in zip(source, delta, strict=True))
        return math.dist(self.center, nearest) <= self.radius



_DEFAULT_SUPPORT_BLOCKS = ("minecraft:dirt", "minecraft:cobblestone")


@dataclass(frozen=True, slots=True)
class NavigationRules:
    """Search bounds, action permissions, and optional edit limits.

    Goal navigation can advance its horizontal search window after confirmed progress.
    The vertical bounds remain relative to the initial feet height.
    max_expansions also sets a separate limit on entity visibility ray cells.
    Fully observed dry routes and permitted water crossings use the same costs.
    Swimming supports calibrated orthogonal crossings with supported banks,
    including gradual submerged approaches to a dry rise.
    An observed route without edits takes priority over an edited route,
    unless prefer_adjacent_edit explicitly selects a verified local dig.
    None edit limits impose no caller cap. A zero limit or an empty digging
    allowlist disables the corresponding action. Protected block positions
    cannot be dug. Default support materials are dirt and cobblestone. Use
    None to select any verified support material from actual inventory.
    Doors are opened only when explicitly permitted. Exclusions also block
    pressure-plate activation. Unqualified coordinates bind to the starting
    dimension of the navigation action.
    Sprinting is an execution option for verified straight dry ground in Survival.
    Parkour also requires sprint permission. It can cross a calibrated straight
    gap or connect two level jumps across observed, supported platforms.
    Nonempty step_regions opt into static centerline costs for ordinary,
    adjacent dry steps without terrain edits, passage actions or following.
    preserve_ordinary_route selects the same step-only execution without
    requiring regions. It preserves the graph route's ordinary steps, not
    an exact physical centerline or a guarantee about future observations.
    """

    search_radius: int = 8
    vertical_radius: int = 4
    max_expansions: int = 16384
    costs: NavigationCosts = NavigationCosts()
    allow_swimming: bool = True
    max_digs: int | None = None
    max_placements: int | None = None
    dig_blocks: tuple[str, ...] | None = None
    support_block: str | tuple[Literal["minecraft:dirt"], Literal["minecraft:cobblestone"]] | None = _DEFAULT_SUPPORT_BLOCKS
    allow_sprinting: bool = True
    open_passages: tuple[_PermissionBlock, ...] = ()
    pressure_passages: tuple[tuple[_PermissionBlock, _PermissionBlock], ...] = ()
    allow_parkour: bool = True
    allow_open_doors: bool = False
    excluded_passages: tuple[_PermissionBlock, ...] = ()
    protected_digs: tuple[_PermissionBlock, ...] = ()
    prefer_feasible_ordinary: bool = False
    step_regions: tuple[NavigationRegion, ...] = ()
    preserve_ordinary_route: bool = False
    prefer_adjacent_edit: bool = False

    def __post_init__(self):
        for name in ("search_radius", "vertical_radius", "max_expansions"):
            value = getattr(self, name)
            if not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if not isinstance(self.costs, NavigationCosts):
            raise TypeError("expected NavigationCosts")
        for name in ("allow_swimming", "allow_sprinting", "allow_parkour", "allow_open_doors",
                     "prefer_feasible_ordinary", "preserve_ordinary_route", "prefer_adjacent_edit"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError(f"{name} must be a bool")
        for name in ("max_digs", "max_placements"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be None or a nonnegative integer")
        regions = tuple(self.step_regions)
        if any(not isinstance(region, NavigationRegion) for region in regions):
            raise TypeError("expected NavigationRegion entries")
        object.__setattr__(self, "step_regions", regions)
        if self._ordinary_steps_only and (self.max_digs != 0 or self.max_placements != 0
                                          or self.allow_swimming or self.allow_sprinting or self.allow_parkour
                                          or self.allow_open_doors or self.open_passages or self.pressure_passages):
            option = "preserve_ordinary_route" if self.preserve_ordinary_route else "step_regions"
            raise ValueError(f"{option} require ordinary dry navigation without edits or passage actions")
        if isinstance(self.dig_blocks, str):
            raise TypeError("dig_blocks must be a sequence of block names")
        if self.dig_blocks is not None:
            object.__setattr__(self, "dig_blocks", tuple(dict.fromkeys(map(_block_name, self.dig_blocks))))
        support = self.support_block
        if support is not None and support != _DEFAULT_SUPPORT_BLOCKS:
            object.__setattr__(self, "support_block", _block_name(support))
        for name in ("open_passages", "excluded_passages", "protected_digs"):
            locations = tuple(dict.fromkeys(map(_permission_block, getattr(self, name))))
            object.__setattr__(self, name, locations)
        pairs = tuple(dict.fromkeys((_permission_block(plate), _permission_block(door))
                                    for plate, door in self.pressure_passages))
        if any(isinstance(plate, BlockRef) and isinstance(door, BlockRef) and plate.dimension != door.dimension
               for plate, door in pairs):
            raise ValueError("a pressure plate and its door must be in the same dimension")
        if len({door for _, door in pairs}) != len(pairs):
            raise ValueError("pressure_passages requires one pressure plate per door")
        object.__setattr__(self, "pressure_passages", pairs)

    @classmethod
    def all_actions(cls, **overrides) -> "NavigationRules":
        """Enable every navigation action, including opening ordinary doors."""
        return cls(**({"allow_open_doors": True, "support_block": None} | overrides))

    @property
    def _ordinary_steps_only(self) -> bool:
        return self.preserve_ordinary_route or bool(self.step_regions)

    @property
    def support_blocks(self) -> tuple[str, ...] | None:
        """Support material choices in preference order, or None for automatic selection."""
        support = self.support_block
        return (support,) if isinstance(support, str) else support

    def _bind_dimensions(self, start_dimension: int) -> "NavigationRules":
        """Make legacy coordinates persistent while keeping every dimension's rules."""
        dimension = _navigation_dimension_id(start_dimension)
        if not (self.open_passages or self.excluded_passages or self.protected_digs or self.pressure_passages
                or self.step_regions):
            return self

        def reference(location):
            return location if isinstance(location, BlockRef) else BlockRef(dimension, location)

        return replace(self, open_passages=tuple(map(reference, self.open_passages)),
                       excluded_passages=tuple(map(reference, self.excluded_passages)),
                       protected_digs=tuple(map(reference, self.protected_digs)),
                       pressure_passages=tuple((reference(plate), reference(door))
                                               for plate, door in self.pressure_passages),
                       step_regions=tuple(replace(region, dimension=dimension) if region.dimension is None else region
                                          for region in self.step_regions))

    def _resolve_dimensions(self, current_dimension: int) -> "NavigationRules":
        """Project persistent rules to the coordinates used by one planning dimension."""
        dimension = _navigation_dimension_id(current_dimension)
        if not (self.open_passages or self.excluded_passages or self.protected_digs or self.pressure_passages
                or self.step_regions):
            return self
        bound = self._bind_dimensions(dimension)

        def local_cells(locations):
            return tuple(ref.pos for ref in locations if ref.dimension == dimension)

        # A denied pressure pair still identifies a plate the route must avoid triggering.
        return replace(bound, open_passages=local_cells(bound.open_passages),
                       excluded_passages=local_cells(bound.excluded_passages),
                       protected_digs=local_cells(bound.protected_digs),
                       pressure_passages=tuple((plate.pos, door.pos) for plate, door in bound.pressure_passages
                                               if door.dimension == dimension),
                       step_regions=tuple(region for region in bound.step_regions if region.dimension == dimension))


    def _region_cost(self, source: Point, destination: Point) -> Fraction | None:
        cost = Fraction(0)
        for region in self.step_regions:
            if region._intersects(source, destination):
                if region.forbidden:
                    return None
                cost += Fraction(region.extra_cost)
        return cost

    def _region_entry(self, feet: Point, cell: Cell) -> bool:
        center = (cell[0] + .5, cell[1], cell[2] + .5)
        return self._region_cost(feet, center) is not None


@dataclass(frozen=True, slots=True)
class BlockFaceMatch:
    position: Cell
    face: int


@dataclass(frozen=True, slots=True)
class BlockInteractionMatch(BlockFaceMatch):
    """A verified surface point in the target block's local coordinates."""

    click_pos: Point


@dataclass(frozen=True, slots=True)
class BlockPlacementMatch(BlockInteractionMatch):
    """A click on ``position`` and ``face`` targeting the adjacent ``destination``."""

    destination: Cell


def _aim_point(matches: tuple[BlockFaceMatch, ...]) -> Point | None:
    for match in matches:
        if isinstance(match, BlockInteractionMatch):
            return tuple(cell + offset for cell, offset in zip(match.position, match.click_pos, strict=True))
    if not matches:
        return None
    match = matches[0]
    return tuple(cell + 0.5 + offset * 0.5 for cell, offset in
                 zip(match.position, FACE_OFFSETS[match.face], strict=True))


@dataclass(frozen=True, slots=True)
class NavigationEdit:
    """A conditional block action from the specified standing cell."""

    kind: Literal["dig", "place"]
    stance: Cell
    position: Cell
    block_name: str

    def __post_init__(self):
        if self.kind not in ("dig", "place"):
            raise ValueError("expected a dig or place edit")
        object.__setattr__(self, "stance", _cell(self.stance))
        object.__setattr__(self, "position", _cell(self.position))
        object.__setattr__(self, "block_name", _block_name(self.block_name))

    @property
    def _tower_landing(self) -> Cell | None:
        if self.kind == "place" and self.position == self.stance:
            x, y, z = self.stance
            return x, y + 1, z
        return None


@dataclass(frozen=True, slots=True)
class NavigationPassage:
    """A conditional empty-hand opening from a known stance."""

    stance: Cell
    position: Cell
    runtime_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class NavigationPlan:
    """Read-only route snapshot with conditional edits and reusable dimension-bound rules."""

    goal: NavigationGoal
    rules: NavigationRules
    dimension_id: int
    start: Cell | None
    status: Literal["found", "partial", "unknown", "unreachable", "range_limited", "budget"]
    nodes: tuple[Cell, ...] = ()
    matches: tuple[BlockFaceMatch, ...] = ()
    cost: Fraction | None = None
    expanded: int = 0
    edits: tuple[NavigationEdit, ...] = ()
    passages: tuple[NavigationPassage, ...] = ()

    @property
    def endpoint(self) -> Cell | None:
        return self.nodes[-1] if self.nodes else None


@dataclass(frozen=True, slots=True)
class NavigationTerrainUpdate:
    """The first watched-cell notice that stopped navigation.

    Before is the applicable planning observation, not necessarily the
    instant before the notice. After is the state reported by that notice.
    Unknown states are None; equal states can be re-announced by a server.
    """

    position: Cell
    kind: str
    layer: int | None
    before: BlockState | None
    after: BlockState | None


@dataclass(frozen=True, slots=True)
class NavigationFrontierSummary:
    """Counts of candidate examinations in a refused frontier search.

    Repeated examinations are counted as work, not unique blocks. Missing
    registered rows include observations excluded by the current dirty fringe.
    No count identifies an obstacle on every possible route.
    """

    examined: int
    stance_unknown: int
    stance_blocked: int
    no_next_scope: int
    searches: int
    known_no_routes: int
    registered_missing: int


@dataclass(frozen=True, slots=True)
class NavigationPlanFailure:
    """Optional evidence about the final owned-frontier refusal.

    Stage is the zero-based observation cut. A position identifies an observed
    blocker or an owner whose observed row could not prove the stance; an
    unproven owner is not necessarily blocked. A window
    diagnosis does not rule out routes outside the selected view.
    """

    stage: int
    phase: Literal["opening_stance", "handoff_stance", "frontier_search", "motion_compile"]
    cause: Literal["missing_observation", "stance_blocked", "stance_unproven",
                   "no_route_in_observed_window", "geometry_unproven", "candidate_refused"]
    role: Literal["support", "body", "halo"] | None = None
    position: Cell | None = None
    frontier: NavigationFrontierSummary | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class NavigationStart:
    """Original centered model cell offered to an owned navigation action.

    This is planning information from the original server opening, not an
    observed current feet position, ground contact, or arrival.
    """

    cell: Cell


@dataclass(frozen=True, slots=True)
class NavigationObservation:
    """A current, unconsumed grounded report for the final owned input.

    Position is the original server MovePlayer coordinate, not a computed
    feet position. This report does not establish arrival or physical rest.
    """

    position: Point
    sequence: int
    client_tick: int
    source: Literal["MovePlayer"] = field(default="MovePlayer", init=False)
    on_ground: Literal[True] = field(default=True, init=False)


@dataclass(frozen=True, slots=True)
class NavigationResult:
    """An execution outcome, submitted moving frames and final block faces.

    A rejected terrain edit carries the known denial in reason. The
    experimental dry executor may provide a model eye position after a
    full input submission, without an observed arrival. An unconfirmed
    mining release can retain the matching historical break receipt from
    this action. That receipt does not establish release or arrival.
    """

    status: Literal["reached", "unknown", "unreachable", "range_limited", "budget", "stopped", "rejected"]
    frames: int
    expanded: int = 0
    stand_position: Cell | None = None
    matches: tuple[BlockFaceMatch, ...] = ()
    reason: str | None = None
    predicted_end_position: Point | None = field(default=None, kw_only=True, compare=False)
    predicted_waypoints: tuple[Point, ...] = field(default=(), kw_only=True, compare=False)
    terrain_update: NavigationTerrainUpdate | None = field(
        default=None, kw_only=True, compare=False, repr=False)
    plan_failure: NavigationPlanFailure | None = field(
        default=None, kw_only=True, compare=False, repr=False)
    mining_release_unconfirmed: bool = field(default=False, kw_only=True, compare=False)
    break_receipt: BlockUpdate | None = field(default=None, kw_only=True, compare=False)


@dataclass(frozen=True, slots=True)
class NavigationEvent:
    """An observation from one execution of the requested navigation goal."""

    kind: Literal["started", "plan", "invalidated", "transition_completed", "passage", "finished"]
    goal: NavigationGoal
    plan: NavigationPlan | None = None
    adopted: bool | None = None
    reason: Literal["position_changed", "stance_unavailable", "edge_unavailable", "goal_unmatched",
                    "dimension_changed", "cancelled", "error"] | None = None
    result: NavigationResult | None = None
    passage: NavigationPassage | None = None
    passage_phase: Literal["opened", "passed", "restored", "restore_unknown", "external_change", "open_unknown"] | None = None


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

    def terrain_goal(self) -> "_GoalState | None":
        """Keep alternatives that can be matched by observing terrain."""
        if not self.children:
            if isinstance(self.goal, (EntityNearGoal, EntityVisibilityGoal)) and self.point is None:
                return None
            return self
        children = tuple(available for child in self.children if (available := child.terrain_goal()) is not None)
        if children == self.children:
            return self
        if not children or (isinstance(self.goal, AllGoal) and len(children) != len(self.children)):
            return None
        return replace(self, children=children)

    def required_foot(self) -> Cell | None:
        if isinstance(self.goal, FootGoal):
            return self.goal.position
        if isinstance(self.goal, AllGoal):
            return next((cell for child in self.children if (cell := child.required_foot()) is not None), None)
        return None

    def has_near_goal(self) -> bool:
        return (isinstance(self.goal, (NearGoal, EntityNearGoal))
                or any(child.has_near_goal() for child in self.children))

    def permits_height(self, low: int, high: int, *, fractional_feet: bool = False) -> bool:
        goal = self.goal
        if isinstance(goal, (FootGoal, BlockFaceGoal)):
            return low <= goal.position[1] <= high
        if isinstance(goal, YGoal):
            return low <= goal.y <= high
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
            return sum((a - b) ** 2 for a, b in zip(cell, target, strict=True))
        return None

    def check(
        self, cell: Cell, *, eye: Point | None = None, visibility_standing: Callable[[], bool] | None = None,
        edited_blocks: "_EditedBlocks | None" = None,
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

        values = []
        children = self.children
        if isinstance(goal, AllGoal):
            # An exact-foot mismatch makes every other requirement irrelevant.
            # Check it before ray probes, without changing unknown or matches
            # when the foot requirement actually holds.
            children = tuple(sorted(children, key=lambda child: not isinstance(child.goal, FootGoal)))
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


type _PlacementOccupancy = Iterable[Box] | Callable[[Cell], bool]


def _placement_blocked(position: Cell, boxes: _PlacementOccupancy) -> bool:
    if callable(boxes):
        return boxes(position)
    return any(
        all(lo < cell + 1 and cell < hi for cell, lo, hi in zip(position, low, high, strict=True))
        for low, high in boxes
    )


def _tower_column(blocks, source: Cell, *, placed: bool = False) -> bool | None:
    x, y, z = source
    destination = (blocks._dry_full_support(source, ordinary_friction=True) if placed
                   else blocks._stance_clearance(source))
    required = (blocks._dry_full_support((x, y - 1, z), ordinary_friction=True),
                destination, *(blocks._stance_clearance((x, height, z)) for height in range(y + 1, y + 4)))
    return False if False in required else True if all(required) else None


def _tower_top_probe(blocks, source: Cell):
    x, y, z = source
    support = (x, y - 1, z)
    reach = blocks.ordinary_placement_selection_range if blocks._survival_touch else _ORDINARY_MINING_REACH
    return _interaction_face_probe(blocks, support, reach, blocks._outline_at, face=1, use_block=True)


def _interaction_face_probe(blocks, position, max_distance, outline_at, *, face=None, track_terrain=False, use_block=False):
    def prepare():
        check_use = use_block and blocks._survival_touch
        limit = min(max_distance, blocks.ordinary_block_use_selection_range) if check_use else max_distance
        probe = _block_interaction_probe(position, dimension_id=blocks.dimension_id, max_distance=limit,
                                         outline_at=outline_at, required_face=face)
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


def _block_placement_probe(goal: BlockPlacementGoal, blocks, *, track_terrain=False) -> Callable[[Point], BlockRaycastResult] | None:
    dimension = blocks.dimension_id
    miss = BlockRaycastResult("miss", dimension)
    unknown = BlockRaycastResult("unknown", dimension)
    with blocks._track_missing_sections() if track_terrain else nullcontext(frozenset()) as destination_missing:
        layers = tuple(blocks.observed_block(goal.destination, layer=layer) for layer in (0, 1))
    if any(block is not None and block.is_air is False for block in layers):
        return None
    destination_known = all(block is not None and block.is_air is True for block in layers)

    max_distance = (blocks.ordinary_placement_selection_range if goal.max_distance is None
                    else goal.max_distance)
    candidates = []
    x, y, z = goal.destination
    for face, (dx, dy, dz) in FACE_OFFSETS.items():
        support = (x - dx, y - dy, z - dz)
        with blocks._track_missing_sections() if track_terrain else nullcontext(frozenset()) as support_missing:
            supported = blocks._placement_support(support)
        if supported is False:
            continue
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
                                        track_terrain=track_terrain)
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
                                   track_terrain=track_terrain, use_block=goal.use_block)


def _resolve_goal(
    goal: NavigationGoal, blocks, entity_feet: Callable[[int], Point | None],
    visibility_budget: _VisibilityScanBudget | None, *, track_terrain=False,
) -> _GoalState:
    if isinstance(goal, BlockFaceGoal):
        return _GoalState(goal, block_exists=_block_exists(blocks, goal.position))
    if isinstance(goal, (BlockInteractionGoal, BlockPlacementGoal)):
        return _GoalState(goal, interaction_probe=_interaction_probe(goal, blocks, track_terrain=track_terrain))
    if isinstance(goal, NearGoal):
        return _GoalState(goal, point=goal.position)
    if isinstance(goal, EntityNearGoal):
        return _GoalState(goal, point=entity_feet(goal.entity_id))
    if isinstance(goal, EntityVisibilityGoal):
        feet = entity_feet(goal.entity_id)
        if feet is not None:
            point = tuple(value + offset for value, offset in zip(feet, goal.aim_offset, strict=True))
            if all(map(math.isfinite, point)):
                assert visibility_budget is not None
                return _GoalState(goal, point=point,
                                  visibility_probe=_entity_visibility_probe(goal, point, blocks, visibility_budget))
    if isinstance(goal, (AnyGoal, AllGoal)):
        children = tuple(_resolve_goal(child, blocks, entity_feet, visibility_budget, track_terrain=track_terrain)
                         for child in goal.goals)
        return _GoalState(goal, children=children)
    return _GoalState(goal)


def _runout(source: Cell, landing: Cell) -> Cell:
    return 2 * landing[0] - source[0], landing[1], 2 * landing[2] - source[2]


def _is_gap_jump(source: Cell, landing: Cell) -> bool:
    dx, dz = abs(landing[0] - source[0]), abs(landing[2] - source[2])
    return source[1] == landing[1] and (dx, dz) in ((2, 0), (0, 2))


def _is_stone_ledge_drop(source: Cell, landing: Cell) -> bool:
    return (source[1] - landing[1] in _STONE_DROP_HEIGHTS
            and abs(landing[0] - source[0]) + abs(landing[2] - source[2]) == 1)


def _is_lower_slab_lane(source: Cell, destination: Cell) -> bool:
    dx, dz = abs(destination[0] - source[0]), abs(destination[2] - source[2])
    return destination[1] == source[1] and (dx == 0 or dz == 0) and dx + dz in _LOWER_SLAB_STRIDES


def _parkour_lane(source: Cell, landing: Cell) -> tuple[Cell, ...] | None:
    x, y, z = source
    dx, dz = landing[0] - x, landing[2] - z
    if y != landing[1] or (abs(dx), abs(dz)) not in ((_PARKOUR_STRIDE, 0), (0, _PARKOUR_STRIDE)):
        return None
    dx, dz = dx // _PARKOUR_STRIDE, dz // _PARKOUR_STRIDE
    return tuple((x + i * dx, y, z + i * dz) for i in range(_PARKOUR_STRIDE + 2))


@dataclass(frozen=True, slots=True)
class _ParkourChain:
    runway: tuple[Cell, ...]
    middle: Cell
    landing: Cell
    second_drive_limit: int = 1
    first_yaw: float | None = None


def _water_crossing_span(source: Cell, landing: Cell) -> int | None:
    dx, dz = abs(landing[0] - source[0]), abs(landing[2] - source[2])
    span = dx + dz
    if landing[1] == source[1] and (dx == 0 or dz == 0) and span >= 4:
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


@dataclass(frozen=True, slots=True, eq=False)
class _RouteRank:
    cost: Fraction
    parent: "_RouteRank | None"
    move: int
    openings: int = 0
    detours: int = 0

    def __lt__(self, other: "_RouteRank") -> bool:
        # Dijkstra enqueues equal-cost routes in predecessor settlement
        # order, then move order. Walk linked ranks without recursion.
        ordered = False
        left, right = self, other
        while left is not right:
            if left.cost != right.cost:
                return left.cost < right.cost
            if left.openings != right.openings:
                return left.openings < right.openings
            if left.move != right.move:
                ordered = left.move < right.move
            if left.parent is None or right.parent is None:
                break
            left, right = left.parent, right.parent
        return ordered


@dataclass(frozen=True, slots=True)
class _EditState:
    dug: frozenset[Cell] = frozenset()
    placed: frozenset[tuple[Cell, int]] = frozenset()
    opened: frozenset[tuple[Cell, int]] = frozenset()
    dig_count: int = 0


_NO_EDITS = _EditState()


@dataclass(frozen=True, slots=True)
class _WindowHandoff:
    stance: Cell
    next_cell: Cell
    remaining_nodes: int
    prefix_cost: Fraction
    before_edit: bool
    detour: bool = False


@dataclass(frozen=True, slots=True)
class _TerrainFrontier:
    nodes: tuple[Cell, ...]
    cost: Fraction
    sections: frozenset[tuple[int, int, int]]
    exit_to: Cell | None = None
    observation_only: bool = False
    clipped_observation: bool = False


class _EditedBlocks(Blocks):
    """Apply conditional effects only to the read side of the standing graph."""

    def __init__(self, source: Blocks, edits: _EditState, supports: tuple[tuple[BlockState, int], ...] | None):
        self._source = source
        self._edits = edits
        available = {state.runtime_id: state for state, _ in supports or ()}
        self._placed = {cell: available[runtime_id] for cell, runtime_id in edits.placed}
        self.dimension_id = source.dimension_id
        self.hashed_runtime_ids = source.hashed_runtime_ids
        self._protocol = source._protocol
        self._custom_blocks = source._custom_blocks
        self._opened = dict(edits.opened)

    @property
    def _navigation_revision(self):
        return self._source._navigation_revision

    @property
    def _survival_touch(self) -> bool:
        return self._source._survival_touch

    @property
    def ordinary_mining_selection_range(self) -> float:
        return self._source.ordinary_mining_selection_range

    @property
    def ordinary_placement_selection_range(self) -> float:
        return self._source.ordinary_placement_selection_range

    def _can_read_block_state(self) -> bool:
        # A hypothetical view has no transport of its own. Keep the original
        # session's protocol and verified vanilla palette authority.
        return self._source._can_read_block_state()

    def observed_block(self, position, *, layer=0):
        if layer == 0:
            if position in self._opened:
                return BlockObservation(position, self._opened[position], layer, False)
            if position in self._edits.dug:
                return BlockObservation(position, None, layer, True)
            if (placed := self._placed.get(position)) is not None:
                return BlockObservation(position, placed.runtime_id, layer, False)
        return self._source.observed_block(position, layer=layer)

    def observed_block_state(self, position, *, layer=0):
        if layer == 0:
            if position in self._opened:
                runtime_id = self._opened[position]
                details = self._source._block_state_details(runtime_id)
                if details is not None:
                    return BlockStateObservation(position, runtime_id, layer, *details)
            if position in self._edits.dug:
                return BlockStateObservation(position, None, layer, "minecraft:air", {})
            if (placed := self._placed.get(position)) is not None:
                return BlockStateObservation(position, placed.runtime_id, layer, placed.name, placed.properties)
        return self._source.observed_block_state(position, layer=layer)


class _OrdinaryPlanEdgeMemo:
    """Definite non-entry geometry within one read-only plan and terrain collector."""

    def __init__(self, graph):
        self.graph = graph
        self._reads = None
        self._revision = None
        self._edges = {}

    def edge(self, source, destination):
        blocks = self.graph.blocks
        reads = blocks._collect_navigation_reads
        revision = blocks._navigation_revision
        if reads is not self._reads or revision != self._revision:
            self._edges.clear()
            self._reads, self._revision = reads, revision
        # The first computation must record actual dependencies in the same
        # collector. Missing sections have their own per-probe observations;
        # keep those probes (and every uncertain result) on the ordinary path.
        if reads is None or reads.changed or blocks._missing_sections is not None:
            return self.graph.edge(source, destination)
        key = source, destination
        if key in self._edges:
            return self._edges[key]
        result = self.graph.edge(source, destination)
        if result is not None and len(self._edges) < 32768:
            self._edges[key] = result
        return result


class _StandingGraph:
    def __init__(self, blocks, start: Cell, rules: NavigationRules, *, allow_vertical: bool,
                 allow_gap: bool = False, allow_stone_ledge_drop: bool = False, allow_ladder: bool = False,
                 allow_water: bool = False, allow_lower_slab_lane: bool = False,
                  allow_short_descent: bool = False, allow_door: bool = False,
                  grass_path_walking: Callable[[], bool] | None = None, carpet_walking: bool = False,
                  ascent_jump_boost: int | None = 0,
                  allow_parkour: bool = False,
                  parkour_chains: Callable[[Blocks, Cell, Callable[[Cell], bool], Callable[[], bool] | None,
                                            bool, Cell | None],
                                           dict[Cell, _ParkourChain]] | None = None):
        self.blocks = blocks
        self.origin = start
        self._min_y = start[1] - rules.vertical_radius
        self._max_y = start[1] + rules.vertical_radius
        self.rules = rules
        self.allow_vertical = allow_vertical
        self.allow_gap = allow_gap
        self.allow_parkour = allow_parkour and not rules._ordinary_steps_only
        self._parkour_chains = parkour_chains if self.allow_parkour else None
        self._parkour_sources = {}
        self._parkour_terrain = None
        self.allow_stone_ledge_drop = allow_stone_ledge_drop and not rules._ordinary_steps_only
        self.allow_ladder = allow_ladder and not rules._ordinary_steps_only
        dimension = blocks.dimension_bounds if self.allow_ladder else None
        self._ladder_min_y = self._min_y if dimension is None else max(self._min_y, dimension.min_y)
        self._ladder_max_y = self._max_y if dimension is None else min(self._max_y, dimension.max_y_exclusive - 1)
        self.allow_short_descent = allow_short_descent
        self.allow_door = allow_door and not rules._ordinary_steps_only
        self.shared_passages = ()
        self.excluded_pressure_plates = frozenset(plate for plate, door in rules.pressure_passages
                                                   if door in rules.excluded_passages)
        self.allow_water = allow_water and not rules._ordinary_steps_only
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
        return False if False in checks else True if all(checks) else None

    def pressure_runout(self, cell):
        # A stopping cell may be carpeted, but it must stand on its own as
        # ordinary dry terrain, even if an adjacent mechanism is authorized.
        stance = (self.blocks._carpet_walk_stance(cell)
                  if self.carpet_walking and self.blocks._walking_carpet(cell)
                  else self.blocks._flat_stance(cell, allow_vegetation=True))
        support = self.blocks._door_walk_support(cell)
        return False if stance is False or support is False else True if stance and support else None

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
        checks = self.blocks._door_walk_support(cell), self.blocks._stance_clearance((x, y + 1, z))
        return False if False in checks else True if all(checks) else None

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
                and not (self.carpet_walking and self.blocks._walking_carpet(cell))
                and self._level_stance(cell) is not True)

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
            height = traversal_stance(self.blocks, source)
            if height is False or height is None:
                return height
            feet = source[0] + .5, height, source[2] + .5
        height = traversal_stance(self.blocks, destination)
        if height is False or height is None:
            return height
        end = destination[0] + .5, destination[2] + .5
        swept = traversal_sweep(self.blocks, feet, end, end_height=height, axis_orders=True)
        return None if swept is None else swept is not False

    def walk_stance(self, cell: Cell) -> bool | None:
        if self.is_door(cell):
            panel = self.blocks._open_door_panel(cell)
            support = self.blocks._door_walk_support(cell)
            if panel is False or support is False:
                return False
            return None if panel is None else support
        if self.carpet_walking and self.blocks._walking_carpet(cell):
            return self.blocks._carpet_walk_stance(cell)
        if any(plate == cell for plate, _ in self.rules.pressure_passages):
            return self.pressure_stance(cell)
        if self.tread_kind(cell) is not None:
            level = tread_stance(self.blocks, cell)
            return None if level is None else level is not False
        if self.traversal_cell(cell):
            level = traversal_stance(self.blocks, cell)
            return None if level is None else level is not False
        return self._level_stance(cell)

    def _level_stance(self, cell: Cell) -> bool | None:
        stance = self.blocks._flat_stance(cell, allow_vegetation=True)
        if stance is False and self.grass_path_walking is not None and self.grass_path_walking():
            return self.blocks._dry_grass_path_stance(cell)
        return stance

    def _observed_goal_tread_height(self, cell: Cell) -> float | Literal[False] | None:
        if self.tread_kind(cell) is not None:
            return tread_stance(self.blocks, cell)
        if self._traversal_shape_cell(cell):
            return traversal_stance(self.blocks, cell)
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
            height = (traversal_stance if traversal else tread_stance)(self.blocks, cell)
            if height is not None and height is not False:
                return cell[0] + .5, height, cell[2] + .5
        return None

    def _traversal_only_stance(self, cell: Cell, eye: Point | None) -> bool:
        feet = None if eye is None else (eye[0], eye[1] - 1.62, eye[2])
        if feet is not None and self.traversal_pose(cell, feet):
            height = traversal_footing(self.blocks, feet)
        elif self.traversal_cell(cell):
            height = traversal_stance(self.blocks, cell)
        else:
            return False
        return height is not None and height is not False

    def _follow_stop_feet(self, cell: Cell) -> Point | None:
        if self.is_door(cell) or any(plate == cell for plate, _ in self.rules.pressure_passages):
            return None
        if self.traversal_cell(cell):
            height = traversal_stance(self.blocks, cell)
        elif self.walk_stance(cell) is True:
            height = tread_stance(self.blocks, cell)
        else:
            return None
        if height is None or height is False:
            return None
        return cell[0] + .5, height, cell[2] + .5

    def _region_step_cost(self, source: Cell, destination: Cell) -> Fraction | None:
        # Scope: ordinary adjacent dry steps. Long/vertical compound motion
        # cannot silently bypass the region estimate.
        if (max(abs(a - b) for a, b in zip(source, destination, strict=True)) > 1
                or (source != destination and source[::2] == destination[::2])):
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
        edited_blocks = self.blocks if isinstance(self.blocks, _EditedBlocks) else None
        feet = self._goal_feet(cell, eye, edge_pose=edge_pose) if goal.has_near_goal() else None
        return goal.check(cell, eye=eye, visibility_standing=visibility_standing,
                          edited_blocks=edited_blocks,
                          interaction_stance=self._interaction_stance if self.grass_path_walking else None,
                          edge_pose=edge_pose, feet=feet, traversal_only=self._traversal_only_stance)

    def _interaction_stance(self, cell: Cell) -> bool | None:
        return self.blocks._flat_stance(cell, allow_vegetation=True)

    def in_bounds(self, cell: Cell) -> bool:
        return self._min_y <= cell[1] <= self._max_y and self._in_horizontal_bounds(cell)

    def _in_horizontal_bounds(self, cell: Cell) -> bool:
        return (abs(cell[0] - self.origin[0]) <= self.rules.search_radius
                and abs(cell[2] - self.origin[2]) <= self.rules.search_radius)

    def _water_shore(self, source: Cell, landing: Cell, span: int, *, bounded: bool = True):
        if not self.allow_water:
            return False
        x, y, z = landing
        dx, dz = (x - source[0]) // span, (z - source[2]) // span
        shore = self.blocks._still_water_crossing(source, dx, dz, span) if span in _WATER_SPANS else False
        if shore is False:
            roofed = self.blocks._roofed_water_crossing(source, dx, dz, span)
            if isinstance(roofed, _RoofedWaterShore):
                return roofed if not bounded or self.in_bounds(landing) else False
            shore = self.blocks._wading_water_crossing(source, dx, dz, span)
            if roofed is None and shore is False:
                return None
        if isinstance(shore, _WadingShore):
            # The last submerged rise must deliver contact at the lip. A
            # flat wade before it has not supplied the required launch pose.
            if shore.depths[-2] == 1:
                return None
            return shore if not bounded or (self.in_bounds(landing)
                                             and self.in_bounds((x + dx, y, z + dz))) else False
        if not bounded or not isinstance(shore, tuple):
            return shore
        length, backstop, shallow_entry = shore
        available = 0
        for offset in range(length):
            if not self.in_bounds((x + dx * offset, y, z + dz * offset)):
                break
            available += 1
        # An open landing spans the lip and the next supported cell. A
        # blocked landing must keep its actual stopping face in the model.
        if available < (length if backstop else 2):
            return False
        return available, backstop, shallow_entry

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
                    and self.blocks._dry_grass_path_stance(foot) is True):
                return None
        if isinstance(goal.goal, EntityVisibilityGoal) and goal.point is not None:
            cell = tuple(map(math.floor, goal.point))
            outline, _ = self.blocks._outline_at(cell)
            # A ray from another standing position must hit a full cube that contains its aim point.
            if outline == _UNIT_BOX and self.blocks._stance_clearance(cell) is False:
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

    def _follow_window_intersects(self, point: Point, radius: float) -> bool:
        def nearest_column(coordinate, center):
            cells = self.rules.search_radius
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
                    self.blocks._stance_air(self.blocks.observed_block(floor, layer=1)),
                ))
            else:
                checks.append(self.blocks._parkour_support(floor))
            checks.extend(self.blocks._stance_clearance((x, y + h, z)) for h in range(4))
        return False if False in checks else True if all(checks) else None

    def parkour_chains(self, source: Cell, expired: Callable[[], bool] | None = None, *,
                       adaptive: bool = True, destination: Cell | None = None) -> dict[Cell, _ParkourChain]:
        if self._parkour_chains is None:
            return {}
        terrain = self.blocks._navigation_revision, self.origin
        if terrain != self._parkour_terrain:
            self._parkour_terrain = terrain
            self._parkour_sources = {}
        edits = self.blocks._edits if isinstance(self.blocks, _EditedBlocks) else _NO_EDITS
        complete_key = source, adaptive, edits
        key = complete_key if destination is None else (*complete_key, destination)
        if destination is not None and (complete := self._parkour_sources.get(complete_key)) is not None:
            edge = complete.get(destination)
            return {} if edge is None else {destination: edge}
        if key not in self._parkour_sources:
            generated = self._parkour_chains(self.blocks, source, self.in_bounds, expired, adaptive, destination)
            if expired is not None and expired():
                return {}
            self._parkour_sources[key] = generated
        return self._parkour_sources[key]

    def ordinary_edge(self, source: Cell, destination: Cell, *, start=None):
        dx = abs(destination[0] - source[0])
        dz = abs(destination[2] - source[2])
        dy = destination[1] - source[1]
        if self.allow_gap and dy == 0 and (
            _is_gap_jump(source, destination) or start is not None and max(dx, dz) == 1
        ):
            kind = "jump"
        elif self.allow_short_descent and self.allow_vertical and dy == -1 and max(dx, dz) == 1:
            kind = "drop"
        else:
            return False
        unknown_gap = False
        if kind == "jump" and _is_gap_jump(source, destination):
            middle = tuple((a + b) // 2 for a, b in zip(source, destination, strict=True))
            x, y, z = middle
            # A supported column between the banks is not a gap. Its closed
            # passage or other obstacle retains its own crossing contract.
            floor = (x, y - 1, z)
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
            unknown_gap = support is None or boxes is None
        stance = self._level_stance(destination)
        if stance is False:
            return False
        # Unknown terrain beyond the lip matters only if takeoff is possible.
        launch = _ordinary_launch_pose(self.blocks, source, start)
        if launch is False:
            return False
        if launch is None or stance is None or unknown_gap:
            return None
        edge = _ordinary_step_edge(self.blocks, destination, kind, launch)
        if isinstance(edge, _OrdinaryEdge) or kind != "drop" or not self.allow_gap:
            return edge
        hop = _ordinary_step_edge(self.blocks, destination, "jump", launch)
        return None if edge is None and hop is False else hop

    def edge(self, source: Cell, destination: Cell, *, check_descent_source: bool = True,
             bounded: bool = True, ascent_start: tuple[Point, tuple[float, float]] | None = None,
             tread_origin: Point | None = None, allow_ordinary: bool = True,
             ordinary_start=None, allow_parkour: bool = True) -> bool | None:
        if not self._min_y <= destination[1] <= self._max_y or (bounded and not self._in_horizontal_bounds(destination)):
            return False
        if self.rules._ordinary_steps_only and self._region_step_cost(source, destination) is None:
            return False
        for plate, door in self.rules.pressure_passages:
            if destination == plate and source != plate:
                space = self.pressure_space(plate, door)
                if space is not True:
                    return space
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
            return False if False in checks else True if all(checks) else None
        if any(plate in (source, destination) for plate, _ in self.rules.pressure_passages):
            if source[1] != destination[1] or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1:
                return False
            checks = self.walk_stance(source), self.walk_stance(destination)
            return False if False in checks else True if all(checks) else None
        uses_traversal = self.uses_traversal(source, destination)
        if uses_traversal:
            traversed = self.traversal_edge(source, destination, feet=tread_origin)
            if traversed is True or source[1] == destination[1]:
                return traversed
        if self.carpet_walking and (self.blocks._walking_carpet(source) or self.blocks._walking_carpet(destination)):
            if source[1] != destination[1] or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1:
                return False
            allow_path = self.grass_path_walking is not None and self.grass_path_walking()
            stances = tuple(self.blocks._carpet_walk_stance(cell, allow_path=allow_path)
                            for cell in (source, destination))
            return False if False in stances else True if all(stances) else None
        parkour = self.parkour_edge(source, destination, bounded=bounded) if (
            self.allow_parkour and allow_parkour
        ) else False
        if parkour is True:
            return True
        if self.uses_tread(source, destination):
            direct = False if tread_origin is None else tread_direct(self.blocks, tread_origin, destination)
            if direct is True:
                return True
            entry = True if tread_origin is None else tread_direct(self.blocks, tread_origin, source)
            if entry is not True:
                return None if direct is None or entry is None else False
            first = tread_stance(self.blocks, source)
            if first is None or first is False:
                return first
            x, _, z = source
            centered = tread_direct(self.blocks, (x + .5, first, z + .5), destination)
            return None if direct is None and centered is False else centered
        if (span := _water_crossing_span(source, destination)) is not None:
            shore = self._water_shore(source, destination, span, bounded=bounded)
            if isinstance(shore, (tuple, _RoofedWaterShore, _WadingShore)):
                if self._water_entry_filter is None or self._water_entry_filter(shore):
                    return True
                shore = False
            if not _is_lower_slab_lane(source, destination):
                return None if shore is False and parkour is None else shore
        if _is_lower_slab_lane(source, destination):
            if not self.allow_lower_slab_lane or (bounded and not self.in_bounds(source)):
                return False
            span = abs(destination[0] - source[0]) + abs(destination[2] - source[2])
            dx, dz = (destination[0] - source[0]) // span, (destination[2] - source[2]) // span
            return self.blocks._lower_slab_lane(source, dx, dz, span)
        if _is_gap_jump(source, destination):
            gap = self.blocks._gap_jump(source, destination) if self.allow_gap else False
            if gap is True or not allow_ordinary:
                return gap
            ordinary = self.ordinary_edge(source, destination, start=ordinary_start)
            return True if isinstance(ordinary, _OrdinaryEdge) else None if gap is None else ordinary
        if source[1] == destination[1]:
            if (allow_parkour and self._parkour_chains is not None
                    and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) > 1):
                return False
            return self._level_stance(destination)
        if not self.allow_vertical:
            return False
        if destination[1] > source[1]:
            if _is_ladder_climb(source, destination):
                return ladder
            if self.ascent_jump_boost == 0:
                return destination[1] - source[1] == 1 and self.blocks._ascent_step(source, destination)
            if (self.ascent_jump_boost is None or destination[1] - source[1] != 1
                    or abs(destination[0] - source[0]) + abs(destination[2] - source[2]) != 1):
                return False
            speed = _JUMP_TAKEOFF_SPEED + _JUMP_BOOST_PER_LEVEL * self.ascent_jump_boost
            frames = self.blocks._boosted_ascent_frames(source, destination, speed, start=ascent_start)
            return None if frames is None else bool(frames)
        if _ladder_descent_geometry(source, destination) is not None:
            return ladder
        if source[1] - destination[1] == 1 and all(source[a] != destination[a] for a in (0, 2)):
            ordinary = self.ordinary_edge(source, destination, start=ordinary_start) if allow_ordinary else False
            return True if isinstance(ordinary, _OrdinaryEdge) else ordinary
        descent = self._descent_edge(source, destination, bounded, check_descent_source)
        if (descent is True or not allow_ordinary
                or self.in_bounds(destination) and not self.in_bounds(_runout(source, destination))):
            return descent
        ordinary = self.ordinary_edge(source, destination, start=ordinary_start)
        return True if isinstance(ordinary, _OrdinaryEdge) else None if descent is None else ordinary

    def _descent_edge(self, source, destination, bounded, check_descent_source):
        buffer = _runout(source, destination)
        buffer_in_bounds = not bounded or self.in_bounds(buffer)
        if not buffer_in_bounds and not self.allow_short_descent:
            return False
        if _is_stone_ledge_drop(source, destination):
            last = _runout(destination, buffer)
            return self.blocks._stone_ledge_drop(source, (destination, buffer, last)) if (
                self.allow_stone_ledge_drop and buffer_in_bounds and (not bounded or self.in_bounds(last))
            ) else False
        if source[1] - destination[1] != 1:
            return False
        if (buffer_in_bounds and self.allow_short_descent and self.grass_path_walking is not None
                and self.grass_path_walking() and self.blocks._dry_grass_path_stance(destination) is not False):
            return self.blocks._short_descent(source, destination, buffer, path_landing=True)
        required = (
            self.blocks._flat_stance(source, allow_vegetation=True) if check_descent_source else True,
            self.blocks._descent_landing(destination),
        )
        if False in required:
            return False
        clearance = self.blocks._descent_landing(buffer, runout=True)
        if not buffer_in_bounds:
            # Only the short motion can read the runout without entering it.
            if clearance is True:
                return False
            clearance = self.blocks._short_descent(source, destination, buffer)
        elif clearance is not True and self.allow_short_descent:
            short = self.blocks._short_descent(source, destination, buffer)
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

    def _ladder_backing(self, cell: Cell) -> bool | None:
        support = self.blocks._stance_support(cell)
        dry = self.blocks._stance_air(self.blocks.observed_block(cell, layer=1))
        if support is True and not self.blocks._has_full_collision(cell):
            return False
        return False if False in (support, dry) else True if support and dry else None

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
            for height, rung_y in enumerate(levels, 1):
                if self.blocks._ladder_rung((rx, rung_y, rz), facing) is False:
                    break
                if self._ladder_backing((rx - fx, rung_y, rz - fz)) is False:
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
        first = self.blocks._ladder_rung(rung, facing)
        if first is False:
            return False
        required = [first]
        required.extend(self.blocks._ladder_rung((x, y, z), facing) for y in range(bottom + 1, top))
        required.extend(self._ladder_backing((x + dx, y, z + dz)) for y in range(bottom, top))
        if False in required:
            return False
        return True if all(required) else None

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
                    self._ladder_backing(ladder.at(0, low - 1)),
                    self._ladder_backing(ladder.at(-1, low - 1)),
                    self._ladder_backing((platform.upper[0], y, platform.upper[2])),
                    self.blocks._stance_clearance(ladder.at(-1, low)),
                    self.blocks._stance_clearance(ladder.at(-1, low + 1)),
                    self.blocks._stance_air(self.blocks.observed_block(platform.hatch, layer=1))]
        if False in required:
            return False
        if not all(required):
            return None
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

    def _moves_toward(self, source: Cell, dx: int, dz: int, moves, up: Fraction, down: Fraction, walk: Fraction):
        x, y, z = source
        # A ladder includes support, ascent/descent and settling through its horizontal approach.
        # Compare it with parkour using at least the cost of that much level walking.
        ladder_floor = _LADDER_STRIDE * walk if self.allow_parkour else 0
        for dy, stride, cost in moves:
            yield (x + stride * dx, y + dy, z + stride * dz), stride, cost
        for dy, stride, cost in self._ladder_moves(source, dx, dz, up, down):
            yield (x + stride * dx, y + dy, z + stride * dz), stride, max(ladder_floor, cost)
        if not self.allow_ladder or not self.allow_vertical or self.ascent_jump_boost != 0:
            return
        rx, rz = x + _LADDER_APPROACH * dx, z + _LADDER_APPROACH * dz
        if self.blocks._ladder_rung((rx, y, rz), _HORIZONTAL_FACES[-dx, 0, -dz]) is True:
            for rung_y in range(y, self._ladder_max_y):
                if self.blocks._ladder_rung((rx, rung_y, rz), _HORIZONTAL_FACES[-dx, 0, -dz]) is False:
                    break
                top = rung_y + 2
                for side in (-1, 1):
                    yield (rx + dz * side, top, rz - dx * side), _LADDER_STRIDE, max(ladder_floor, up * (top - y))
        facing = _HORIZONTAL_FACES[dx, 0, dz]
        for side in (-1, 1):
            rx, rz = x + dz * side, z - dx * side
            if self.blocks._ladder_rung((rx, y - 2, rz), facing) is not True:
                continue
            for rung_y in range(y - 2, self._ladder_min_y - 1, -1):
                if self.blocks._ladder_rung((rx, rung_y, rz), facing) is False:
                    break
                yield (rx + _LADDER_APPROACH * dx, rung_y, rz + _LADDER_APPROACH * dz), _LADDER_STRIDE, (
                    max(ladder_floor, down * (y - rung_y))
                )

    def _ladder_deck_cell(self, cell: Cell) -> bool | None:
        x, y, z = cell
        required = [self._ladder_backing((x, y - 1, z))]
        required.extend(self.blocks._stance_clearance((x, height, z)) for height in range(y, y + 3))
        return False if False in required else True if all(required) else None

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
        required = [column, self._ladder_deck_cell(landing), self._ladder_backing(at(0, sy - 1)),
                    self._ladder_backing(at(1, sy - 1)), self._ladder_backing(at(_LADDER_APPROACH, sy - 1)),
                    self.blocks._stance_clearance(source), self.blocks._stance_clearance(at(0, sy + 1))]
        required.extend(self.blocks._stance_clearance(at(1, y)) for y in range(sy, ty + 3))
        required.extend(self.blocks._stance_clearance(at(_LADDER_APPROACH, y)) for y in range(ty, ty + 3))
        if False in required:
            return False
        return True if all(required) else None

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
        required = [column, self._ladder_backing(at(2, top - 1))]
        required.extend(self._ladder_backing(at(step, bottom - 1))
                        for step in range(-_LADDER_STRIDE, 1))
        required.extend(self.blocks._stance_clearance(at(step, y))
                        for step in (0, 1, 2) for y in range(top, top + 3))
        required.extend(self.blocks._stance_clearance(at(step, y))
                        for step in (-2, -1) for y in range(bottom, top + 2))
        required.extend(self.blocks._stance_clearance(at(-_LADDER_STRIDE, y)) for y in range(bottom, bottom + 3))
        if False in required:
            return False
        return True if all(required) else None

    def _straighten_flat_dogleg_steps(
        self, nodes: tuple[Cell, ...], dry: Callable[[Cell], bool],
        expired: Callable[[], bool] | None, should_pause: Callable[[], bool] | None, expanded: int,
    ) -> Generator[int, None, tuple[Cell, ...]]:
        for i, (a, b, c, d, e) in enumerate(zip(nodes, nodes[1:], nodes[2:], nodes[3:], nodes[4:])):
            if should_pause is not None and should_pause():
                yield expanded
            if expired is not None and expired():
                break
            if not a[1] == b[1] == c[1] == d[1] == e[1]:
                continue
            first = (b[0] - a[0], b[2] - a[2])
            second = (c[0] - b[0], c[2] - b[2])
            if (sum(map(abs, first)) != 1 or sum(map(abs, second)) != 1
                    or first[0] * second[0] + first[1] * second[1]):
                continue
            third = (d[0] - c[0], d[2] - c[2])
            fourth = (e[0] - d[0], e[2] - d[2])
            if third == first and fourth == second:
                # XYXY and XXYY have the same four walk edges, but the latter can cruise.
                elbow = (b[0] + first[0], b[1], b[2] + first[1])
                if (self.in_bounds(elbow) and all(map(dry, (a, b, c, d, e, elbow)))
                        and self.edge(b, elbow) is True and self.edge(elbow, d) is True):
                    return nodes[:i + 2] + (elbow,) + nodes[i + 3:]
            elif (fourth == first and _is_lower_slab_lane(c, d)
                  and third[0] * first[0] + third[1] * first[1] > 0):
                if i + 5 < len(nodes):
                    f = nodes[i + 5]
                    following = (f[0] - e[0], f[2] - e[2])
                    if following[0] * first[0] + following[1] * first[1] > 0 and not (
                            following[0] * second[0] + following[1] * second[1]):
                        continue  # Moving the turn would only add it back at the join.
                # Keep the slab span and its straight runout, but move the sideways step after them.
                bank = (d[0] - second[0], d[1], d[2] - second[1])
                runout = (e[0] - second[0], e[1], e[2] - second[1])
                if (all(self.in_bounds(cell) and dry(cell) for cell in (b, bank, runout, e))
                        and self.edge(b, bank) is True and self.edge(bank, runout) is True
                        and self.edge(runout, e) is True):
                    return nodes[:i + 2] + (bank, runout) + nodes[i + 4:]
        return nodes

    def _window_clips_edge(self, source: Cell, destination: Cell, dx: int, dz: int) -> bool:
        # Some edges need room beyond the landing.
        if not self._min_y <= destination[1] <= self._max_y:
            return False
        if not self.in_bounds(destination):
            return True
        if self.uses_tread(source, destination):
            return False
        if (self.allow_parkour and (lane := _parkour_lane(source, destination)) is not None
                and not self.in_bounds(lane[-1]) and self.parkour_edge(source, destination, bounded=False) is not False):
            return True
        x, y, z = destination
        descent = _ladder_descent_geometry(source, destination)
        if (descent is not None and not self.in_bounds(descent.at(-_LADDER_STRIDE, y))
                and self.ladder_edge(source, destination, bounded=False) is not False):
            return True
        if (span := _water_crossing_span(source, destination)) is not None:
            if (self._water_shore(source, destination, span) is False
                    and isinstance(self._water_shore(source, destination, span, bounded=False),
                                   (tuple, _RoofedWaterShore, _WadingShore))):
                return True
        if _is_stone_ledge_drop(source, destination):
            extra = 2
        elif source[1] - y == 1:
            extra = 1
        else:
            return False
        return not self.in_bounds((x + dx * extra, y, z + dz * extra))

    def _window_handoff_open(
        self, source: Cell, destination: Cell, dx: int, dz: int, *,
        next_window: "_StandingGraph | None" = None, **edge_options,
    ) -> bool:
        if (not self._window_clips_edge(source, destination, dx, dz)
                or self.edge(source, destination, **edge_options) is not False
                or self.edge(source, destination, bounded=False, **edge_options) is not True):
            return False
        if next_window is None:
            next_window = self._with_origin(source)
        return next_window.edge(source, destination, **edge_options) is True

    def _with_origin(self, origin: Cell) -> "_StandingGraph":
        graph = copy(self)
        graph.origin = origin
        return graph

    def _with_edits(self, edits: _EditState, support: tuple[tuple[BlockState, int], ...] | None) -> "_StandingGraph":
        if edits == _NO_EDITS:
            return self
        graph = copy(self)
        graph.blocks = _EditedBlocks(self.blocks, edits, support)
        return graph

    def _supports_to_place(self, place_count: int, placement_materials) -> tuple[tuple[BlockState, int], ...]:
        if (self.blocks._protocol != 2225
                and not (self.blocks._protocol == 2259 and self.blocks._can_read_block_state())):
            return ()
        names = self.rules.support_blocks
        explicit = isinstance(self.rules.support_block, str)
        options = placement_materials or (((names[0], place_count),) if explicit else ())
        supports = []
        for block, count in options:
            if count <= 0 or names is not None and block not in names:
                continue
            # An automatically selected support must not power surrounding blocks.
            if not explicit and block == "minecraft:redstone_block":
                continue
            support = self.blocks._navigation_support_state(block, ordinary_friction=not explicit)
            if support is not None:
                supports.append((support, count))
        return tuple(supports)

    def _tower_step(self, graph, source, edits, support, place_count, placement_boxes, eye):
        x, y, z = source
        above = x, y + 1, z
        blocks = graph.blocks
        # Stationary ordinary placement and jumping onto a freshly placed tower
        # block have different motion/receipt contracts. Keep the latter scoped.
        if (graph.blocks._protocol != 2225 or not graph.allow_gap or not graph.allow_vertical or graph.ascent_jump_boost != 0
                or not graph.in_bounds(above) or len(edits.placed) >= place_count or source in edits.dug
                or _tower_column(blocks, source) is not True
                or any(_placement_blocked((x, height, z), placement_boxes) for height in range(y, y + 4))):
            return None
        used = Counter(runtime_id for _, runtime_id in edits.placed)
        for state, count in support:
            if used[state.runtime_id] >= count:
                continue
            updated = replace(edits, placed=edits.placed | {(source, state.runtime_id)})
            if _tower_column(self._with_edits(updated, support).blocks, source, placed=True) is not True:
                continue
            if eye is None:
                eye = x + .5, y + 1.62, z + .5
            if _tower_top_probe(blocks, source)(eye).status == "hit":
                return above, updated, NavigationEdit("place", source, source, state.name)
        return None

    def _edit_step(
        self, graph: "_StandingGraph", source: Cell, destination: Cell, edits: _EditState,
        support: tuple[tuple[BlockState, int], ...], eye: Point | None,
        can_dig: Callable[[Cell], bool] | None, place_count: int,
        ascent_start: tuple[Point, tuple[float, float]] | None, placement_boxes: _PlacementOccupancy,
        *, clear_runout: bool = False,
    ) -> tuple[_EditState, tuple[NavigationEdit, ...], bool] | None:
        sx, sy, sz = source
        x, y, z = destination
        rising = y == sy + 1
        descending = y == sy - 1
        if not graph.in_bounds(destination) or (y != sy and not graph.allow_vertical):
            return None
        blocks = graph.blocks
        floor = (x, y - 1, z)
        source_floor = (sx, sy - 1, sz)
        stance_evidence = [
            blocks._flat_stance(source, allow_vegetation=descending),
            blocks._stance_air(blocks.observed_block(source_floor, layer=1)),
            blocks._stance_air(blocks.observed_block(floor, layer=1)),
        ]
        clearance = [(destination, not rising and not descending), ((x, y + 1, z), False)]
        if descending:
            # The descent crosses the lower column at the upper standing height.
            clearance.append(((x, y + 2, z), False))
            buffer = _runout(source, destination)
            bx, by, bz = buffer
            stance_evidence.append(blocks._stance_air(blocks.observed_block((bx, by - 1, bz), layer=1)))
            if clear_runout:
                if not graph.in_bounds(buffer):
                    return None
                feet = blocks.observed_block_state(buffer)
                fern = feet is not None and feet.name == "minecraft:fern"
                clearance.extend(((buffer, fern), ((bx, by + 1, bz), False), ((bx, by + 2, bz), False)))
        if False in stance_evidence:
            return None
        confirmed = all(stance_evidence)
        if eye is None:
            eye = (sx + 0.5, sy + 1.62, sz + 0.5)
        if rising:
            clearance.extend((((sx, sy + 2, sz), False), ((sx, sy + 3, sz), False)))
            ceiling = (x, y + 2, z)
            if blocks._ascent_low_roof(ceiling) is not True:
                clearance.append((ceiling, False))
        digs = {}
        placed_cells = {position for position, _ in edits.placed}
        dig_limit = self.rules.max_digs
        dig_materials = self.rules.dig_blocks
        protected = self.rules._resolve_dimensions(blocks.dimension_id).protected_digs if self.rules.protected_digs else ()
        for position, vegetation in clearance:
            clear = blocks._stance_clearance(position, allow_vegetation=vegetation)
            if clear is not False:
                continue
            target = blocks._navigation_dig_target(position)
            if can_dig is None or target is None:
                return None
            material, parts = target
            affected = tuple(part.position for part in parts)
            edit = NavigationEdit("dig", source, affected[0], material.name)
            if edit in digs:
                continue
            extra = tuple(blocks._stance_air(blocks.observed_block(cell, layer=1)) for cell in affected)
            if (dig_limit is not None and edits.dig_count + len(digs) >= dig_limit or False in extra
                    or any(cell in protected or cell in placed_cells for cell in affected)):
                return None
            # Equipment eligibility is independent of the secondary layer checked here.
            if dig_materials is not None and material.name not in dig_materials or not can_dig(edit.position):
                return None
            confirmed &= all(extra)
            digs[edit] = affected

        place = not descending and blocks._stance_support(floor) is False
        material_to_place = None
        if place:
            if (not support or len(edits.placed) >= place_count or floor in edits.dug
                    or blocks._stance_air(blocks.observed_block(floor)) is not True
                    or _placement_blocked(floor, placement_boxes)):
                return None
            counts = Counter(runtime_id for _, runtime_id in edits.placed)
            material_to_place = next((state for state, count in support if counts[state.runtime_id] < count), None)
            if material_to_place is None:
                return None
        if not digs and not place:
            return None

        actions = []
        while digs:
            unresolved = None
            for edit, affected in digs.items():
                safety = tuple(blocks._navigation_dig_clearance(cell) for cell in affected)
                if False in safety:
                    continue
                outline_at = blocks._navigation_door_outline_at if len(affected) > 1 else blocks._outline_at
                hit = trace_mining_face(eye, edit.position, dimension_id=blocks.dimension_id,
                                        max_distance=blocks.ordinary_mining_selection_range, outline_at=outline_at)
                if all(safety) and hit.status == "hit":
                    break
                if hit.status in ("hit", "unknown"):
                    unresolved = edit
            else:
                if unresolved is None:
                    return None
                edit = unresolved
                confirmed = False
            affected = digs.pop(edit)
            actions.append(edit)
            edits = replace(edits, dug=edits.dug.union(affected), dig_count=edits.dig_count + 1)
            blocks = self._with_edits(edits, support).blocks
        if material_to_place is not None:
            probe = _block_placement_probe(BlockPlacementGoal(floor), blocks)
            if probe is None:
                return None
            hit = probe(eye)
            if hit.status == "miss":
                return None
            confirmed &= hit.status == "hit"
            actions.append(NavigationEdit("place", source, floor, material_to_place.name))
            edits = replace(edits, placed=edits.placed | {(floor, material_to_place.runtime_id)})
        edge = self._with_edits(edits, support).edge(source, destination, ascent_start=ascent_start)
        if edge is False:
            return None
        return edits, tuple(actions), confirmed and edge is True

    def _passage_step(self, graph, source, destination, edits, support, eye, ascent_start):
        if not self.in_bounds(destination):
            return None
        passage = _read_passage(graph.blocks, destination)
        if passage is None or passage.opened:
            return None
        axis = passage.travel_axis
        if source[2 - axis] != destination[2 - axis] or source[axis] == destination[axis]:
            return None
        if eye is None:
            x, y, z = source
            eye = (x + .5, y + 1.62, z + .5)
        pressure = graph.pressure_passage(source, destination) is not None
        hit = None
        if not pressure:
            if not graph.passage_click_allowed(destination):
                return None
            hit = _passage_hit(graph.blocks, destination, passage, eye, include_unknown=True)
            if hit is None:
                return None
        updated = replace(edits, opened=edits.opened | {(destination, passage.toggled_id)})
        opened_graph = self._with_edits(updated, support)
        edge = opened_graph.edge(source, destination, ascent_start=ascent_start)
        if edge is False:
            return None
        if pressure:
            runout = tuple(2 * b - a for a, b in zip(source, destination, strict=True))
            exit_edge = opened_graph.edge(destination, runout, bounded=False)
            if exit_edge is False:
                return None
            confirmed = edge is True and exit_edge is True
        else:
            confirmed = edge is True and hit.status == "hit"
        return updated, NavigationPassage(source, destination, passage.parts), confirmed

    def passage_edge_current(self, action, eye, ascent_start):
        step = self._passage_step(self, action.stance, action.position, _NO_EDITS, None, eye, ascent_start)
        return step is not None and step[2] and step[1] == action

    def plan(self, start: Cell, goal: _GoalState, **options) -> NavigationPlan:
        with self.blocks._cache_navigation_blocks() if isinstance(self.blocks, Blocks) else nullcontext():
            return _finish_navigation_search(self._plan_steps(start, goal, **options))

    def _plan_steps(
        self, start: Cell, goal: _GoalState, *, limit: int | None,
        used_ascents: set[tuple[Cell, Cell]] | frozenset[tuple[Cell, Cell]] = frozenset(),
        expired: Callable[[], bool] | None = None,
        start_eye: Point | None = None,
        entry_edge: Callable[[Cell], bool | None] | None = None,
        offset_tread: bool = False,
        ordinary_start=None,
        ascent_start: tuple[Point, tuple[float, float]] | None = None,
        start_visibility_standing: Callable[[], bool] | None = None,
        dry_flat_stance: Callable[[Cell], bool] | None = None,
        window_origins: set[Cell] | frozenset[Cell] | None = None,
        can_dig: Callable[[Cell], bool] | None = None, place_count: int = 0,
        placement_materials: tuple[tuple[str, int], ...] = (),
        placement_boxes: _PlacementOccupancy = (),
        handoffs: list[_WindowHandoff] | None = None, preferred_handoffs: tuple[Cell, ...] = (),
        detour: bool = False, require_edit: bool = True, accept_terrain: Callable[[_TerrainFrontier], bool] | None = None,
        follow_partial: list[NavigationPlan] | None = None,
        should_pause: Callable[[], bool] | None = None,
        defer_walk_edge: Callable[["_StandingGraph", Cell, Cell], bool] | None = None,
    ) -> Generator[int, None, NavigationPlan]:
        expanded = 0
        args = goal.goal, self.rules, self.blocks.dimension_id, start
        if not self.in_bounds(start):
            return NavigationPlan(*args, "unreachable")
        if self.rules._ordinary_steps_only and self._region_step_cost(start, start) is None:
            return NavigationPlan(*args, "unreachable")
        tread_start = self.tread_kind(start) is not None
        actual_feet = None if start_eye is None else (start_eye[0], start_eye[1] - 1.62, start_eye[2])
        traversal_start = actual_feet is not None and self.traversal_pose(start, actual_feet)
        if entry_edge is None and not (tread_start or traversal_start):
            actual_feet = None

        def start_stance():
            if entry_edge is not None:
                return entry_edge(start)
            if actual_feet is not None and (tread_start or traversal_start):
                height = (traversal_footing if traversal_start else tread_footing)(self.blocks, actual_feet)
                return None if height is None else height is not False
            return self.walk_stance(start)

        stance = start_stance()
        if stance is False:
            return NavigationPlan(*args, "unreachable")
        terrain_goal = goal.terrain_goal() if accept_terrain is not None else None
        if terrain_goal is None:
            accept_terrain = None

        def capture_start_frontier():
            with self.blocks._track_missing_sections() as missing:
                start_stance()
            return bool(missing and accept_terrain(_TerrainFrontier((start,), Fraction(0), frozenset(missing))))

        if (stance is None and terrain_goal is not None and window_origins is not None
                and self.rules.search_radius and self._window_metric(terrain_goal, start=start) is not None):
            if (limit is not None and limit <= 0) or (expired is not None and expired()):
                return NavigationPlan(*args, "budget")
            # Every route, including an exit to another window, needs the same starting stance.
            capture_start_frontier()
            return NavigationPlan(*args, "unknown")

        ordinary_memo = (_OrdinaryPlanEdgeMemo(self)
                         if (type(self.blocks) is Blocks and isinstance(goal.goal, (FootGoal, NearXZGoal))
                             and self.rules.max_digs == self.rules.max_placements == 0
                             and not (self.rules.allow_open_doors or self.rules.open_passages
                                      or self.rules.pressure_passages or self.rules.allow_swimming or self.rules.allow_parkour
                                      or self.allow_water or self.allow_parkour)
                             and can_dig is None and not place_count and not placement_materials
                             and handoffs is None and not preferred_handoffs and follow_partial is None)
                         else None)

        def walk_edge(graph, source, destination, *, first, bounded=True):
            if self.rules._ordinary_steps_only and graph._region_step_cost(source, destination) is None:
                return False
            tread_origin = None
            if first and bounded and not graph.in_bounds(destination):
                return False
            if first and offset_tread and entry_edge is not None:
                # Its actual footprint defines entry, including an adjacent diagonal tread.
                return entry_edge(destination)
            if first and traversal_start and entry_edge is None:
                if (abs(source[1] - destination[1]) > 1
                        or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) != 1
                        or graph.is_door(destination)
                        or any(plate == destination for plate, _ in graph.rules.pressure_passages)):
                    return False
                # An observed contact may stand across the edge of this cell. Its center
                # cannot authorize a departure towards some other standing cell.
                return graph.traversal_edge(source, destination, feet=actual_feet)
            if first:
                if actual_feet is not None:
                    traversal = graph.uses_traversal(source, destination)
                    if traversal or graph.uses_tread(source, destination):
                        footing = traversal_footing if traversal else tread_footing
                        height = footing(graph.blocks, actual_feet)
                        if height is None or height is False:
                            return height
                        tread_origin = actual_feet[0], height, actual_feet[2]
                if tread_origin is None and entry_edge is not None:
                    return entry_edge(destination)
            if ordinary_memo is not None and graph is self and not first and bounded:
                result = ordinary_memo.edge(source, destination)
            else:
                result = graph.edge(source, destination, bounded=bounded, ascent_start=ascent_start if first else None,
                                    tread_origin=tread_origin, ordinary_start=ordinary_start if first else None)
            if result is True and defer_walk_edge is not None and defer_walk_edge(graph, source, destination):
                return None
            return result

        def route_to(state, previous, *, using_states=False, edits_by_arrival=None, ranks=None):
            path = []
            actions = []
            while state is not None:
                if should_pause is not None and should_pause():
                    yield expanded
                path.append(state[0] if using_states else state)
                if edits_by_arrival and state in edits_by_arrival:
                    actions.extend(reversed(edits_by_arrival[state]))
                predecessor = previous[state]
                if handoffs is not None and predecessor is not None and state[2] != predecessor[2]:
                    handoffs.append(_WindowHandoff(predecessor[0], state[0], len(path), ranks[predecessor].cost,
                                                  not (predecessor[1].dug or predecessor[1].placed), detour))
                state = predecessor
            if handoffs is not None:
                handoffs.reverse()
            nodes = tuple(reversed(path))
            if (not self.rules._ordinary_steps_only and entry_edge is None and not actions and not handoffs
                    and dry_flat_stance is not None and len(nodes) >= 5):
                nodes = yield from self._straighten_flat_dogleg_steps(nodes, dry_flat_stance, expired,
                                                                     should_pause, expanded)
            ordered = tuple(reversed(actions))
            return (nodes, tuple(action for action in ordered if isinstance(action, NavigationEdit)),
                    tuple(action for action in ordered if isinstance(action, NavigationPassage)))

        def capture_frontier(state, previous, ranks, *, using_states, exit_to=None, goal_missing=(),
                             observation_only=False, clipped_observation=False):
            if stance is None:
                return capture_start_frontier()
            path = []
            while state is not None:
                if should_pause is not None and should_pause():
                    yield expanded
                cell, edits, _ = state if using_states else (state, _NO_EDITS, self.origin)
                path.append((cell, ranks[state].cost, edits))
                state = previous[state]
            nodes, costs, edits_by_node = zip(*reversed(path))
            steps = nodes if exit_to is None else (*nodes, exit_to)
            approach = 0
            for index, (source, destination) in enumerate(pairwise(steps)):
                if should_pause is not None and should_pause():
                    yield expanded
                edits = edits_by_node[min(index + 1, len(nodes) - 1)]
                if edits.dug or edits.placed:
                    return False
                # Request terrain beyond a provable opening, but approach only
                # as far as the live terrain permits with the door still closed.
                graph = search_graph._with_edits(edits, None)
                before = edits_by_node[index]
                first = index == 0
                with self.blocks._track_missing_sections() as missing:
                    if before.opened != edits.opened:
                        opening = self._passage_step(
                            search_graph._with_edits(before, None), source, destination, before, None,
                            start_eye if first else None, ascent_start if first else None,
                        )
                        if opening is None:
                            return False
                        edge = (walk_edge(graph, source, destination, first=first) if opening[2] else None)
                    else:
                        edge = walk_edge(graph, source, destination, first=first, bounded=index < len(nodes) - 1)
                if edge is not True:
                    if edge is not None or not missing:
                        return False
                    if observation_only:
                        if clipped_observation and (index != len(nodes) - 1
                                                    or graph.walk_stance(source) is not True):
                            return False
                        # A real missing section, not an executable or waiting prefix.
                        section = next((key for key in sorted(missing)
                                        if not self.blocks._section_observed(key)
                                        and self.blocks._requestable_column(tuple(a << 4 for a in key)) is not None), None)
                        return bool(section is not None and accept_terrain(
                            _TerrainFrontier((start,), Fraction(0), frozenset({section}),
                                             observation_only=True, clipped_observation=clipped_observation)))
                    return bool(accept_terrain(
                        _TerrainFrontier(nodes[:approach + 1], costs[approach], frozenset(missing), exit_to)))
                if not edits.opened:
                    approach = min(index + 1, len(nodes) - 1)
            return bool(goal_missing and accept_terrain(
                _TerrainFrontier(nodes[:approach + 1], costs[approach], frozenset(goal_missing))))

        def read_face_targets(state, cell):
            if (isinstance(state.goal, BlockFaceGoal) and state.block_exists is None
                    and cell in _block_face_cells(state.goal.position)):
                self.blocks.observed_block(state.goal.position)
            for child in state.children:
                read_face_targets(child, cell)

        down = Fraction(self.rules.costs.down)
        up = Fraction(self.rules.costs.up)
        walk = Fraction(self.rules.costs.walk)
        steps = [(0, 1, walk), (1, 1, up), (-1, 1, down)]
        entry_steps = tuple(steps)
        if self.allow_gap:
            steps.append((0, 2, 2 * walk))
            entry_steps += ((0, 2, 2 * walk),)
        diagonal_drop = ((-1, 1, down + walk),)
        diagonal_entry_steps = ((0, 1, 2 * walk),) + diagonal_drop
        if offset_tread:
            diagonal_entry_steps += ((1, 1, up + walk),)
        directions = _ENTRY_STEPS if self.allow_short_descent else _HORIZONTAL_STEPS

        if self.allow_lower_slab_lane:
            steps.extend((0, span, span * walk) for span in _LOWER_SLAB_STRIDES)
        if self.allow_stone_ledge_drop:
            steps.extend((-height, 1, height * down) for height in _STONE_DROP_HEIGHTS)
        if self.allow_gap and self.allow_vertical:
            steps.append((1, 2, max(2 * walk, walk + up)))
            steps.append((2, 3, max(3 * walk, walk + 2 * up)))
            steps.append((-2, 3, max(3 * walk, walk + 2 * down)))
            steps.append((-1, 2, max(2 * walk, walk + down)))
        uncertain = stance is None
        water_steps = steps + [(0, span, span * walk) for span in _WATER_SPANS]


        def direction_moves(graph, cell, dx, dz):
            nonlocal unresolved_exit
            if not water:
                return moves
            axis, sign = (0, dx) if dx else (2, dz)
            limit = graph.rules.search_radius + sign * (graph.origin[axis] - cell[axis])
            span = graph.blocks._water_surface_extent(cell, dx, dz, limit + 1)
            if span == -1:
                unresolved_exit = True
            if span is not None and span >= 4 and span not in _WATER_SPANS:
                return [*moves, (0, span, span * walk)]
            return moves
        destination = _singleton_goal(goal.goal)
        if isinstance(destination, FootGoal):
            goal_xz = (destination.position[0], destination.position[2])
        elif isinstance(destination, XZGoal):
            goal_xz = destination.position
        else:
            goal_xz = None
        heuristic_xz = goal_xz
        # A face goal can match any of the four exact horizontal foot cells.
        # Their geometry and availability are still checked by the goal and
        # edges, including after permitted edits. Do not pick a single face.
        face_cells = tuple(_block_face_cells(destination.position)) if isinstance(destination, BlockFaceGoal) else ()
        near_bound = (destination if isinstance(destination, NearXZGoal)
                      and self.rules.max_digs == self.rules.max_placements == 0
                      and not self.allow_water else None)
        if (heuristic_xz is None and isinstance(destination, AllGoal)
                and self.rules.max_digs == 0 and self.rules.max_placements == 0
                and not self.allow_parkour):
            feet = tuple(child.position for child in destination.goals if isinstance(child, FootGoal))
            if len(feet) == 1 and all(isinstance(child, (FootGoal, BlockFaceGoal, BlockInteractionGoal))
                                      for child in destination.goals):
                # The interaction conditions do not remove the exact feet requirement.
                # Keep window/admission decisions based on goal_xz as before.
                heuristic_xz = (feet[0][0], feet[0][2])
        # A disjunction of ordinary exact-foot interactions has the minimum
        # of the existing admissible single-foot bounds. No new assumptions
        # about reachable stances, edits, or target visibility are introduced.
        composite_feet = ()
        if (heuristic_xz is None and isinstance(destination, AnyGoal)
                and self.rules.max_digs == self.rules.max_placements == 0
                and not self.allow_parkour):
            feet = tuple(tuple(child.position for child in alternative.goals
                               if isinstance(child, FootGoal))
                         for alternative in destination.goals if isinstance(alternative, AllGoal)
                         and all(isinstance(child, (FootGoal, BlockFaceGoal, BlockInteractionGoal))
                                 for child in alternative.goals))
            if len(feet) == len(destination.goals) and all(len(f) == 1 for f in feet):
                composite_feet = tuple(dict.fromkeys((f[0][0], f[0][2]) for f in feet))
        required_foot = goal.required_foot() if window_origins is not None else None
        prove_across_windows = handoffs is not None
        follow_point = (goal.point if follow_partial is not None and isinstance(goal.goal, EntityNearGoal)
                        and not prove_across_windows and stance is True else None)
        # Ordinary plans search for edits within their current window.
        goal_in_window = prove_across_windows or (
            (required_foot is None or self.in_bounds(required_foot))
            and (goal_xz is None or self._in_horizontal_bounds((goal_xz[0], start[1], goal_xz[1])))
            and (not face_cells or any(map(self.in_bounds, face_cells)))
        )
        if window_origins is not None and follow_point is not None:
            goal_in_window = self._follow_window_intersects(follow_point, goal.goal.radius)
        support = self._supports_to_place(place_count, placement_materials) if goal_in_window else ()
        place_count = sum(count for _, count in support)
        if self.rules.max_placements is not None:
            place_count = min(place_count, self.rules.max_placements)
        dig_enabled = can_dig is not None and self.rules.max_digs != 0 and self.rules.dig_blocks != ()
        can_edit = goal_in_window and (place_count > 0 or dig_enabled)
        pressure_doors = ({door for _, door in self.rules.pressure_passages if door not in self.rules.excluded_passages}
                          if self.allow_door else set())
        can_use_passages = self.allow_door and bool(self.rules.allow_open_doors or self.rules.open_passages or pressure_doors)
        edit_costs = {"dig": Fraction(self.rules.costs.dig), "place": Fraction(self.rules.costs.place)} if can_edit else {}
        water = self.allow_water
        searches = [(False, False)]
        if can_edit:
            searches.append((False, True))
        searches.append((True, can_edit))
        proof_metric = proof_start_distance = None
        preferred_exits = None
        if prove_across_windows:
            assert window_origins is not None
            # Detour proof is strictly verified, with no hypothetical edits
            # or passages. It shares the existing proof's total search budget.
            if detour and (can_edit or can_use_passages or water or require_edit):
                return NavigationPlan(*args, "unreachable")
            proof_metric = self._window_metric(goal, start=start)
            if ((require_edit and not can_edit) or stance is not True
                    or proof_metric is None or not self.rules.search_radius):
                return NavigationPlan(*args, "unreachable")
            proof_start_distance = proof_metric(start)
            if preferred_handoffs:
                preferred_exits = dict(zip((self.origin, *preferred_handoffs[:-1]), preferred_handoffs, strict=True))
            searches = [(False, True)]
        origin_distance = distance_to_goal = None
        partial = None
        clipped = unresolved_exit = foot_unmatched = optimistic_match = False
        confirmed = frozenset()
        follow_search = None

        def finish_without_route(status):
            result = NavigationPlan(*args, status, expanded=expanded)
            if follow_search is None or partial is not None:
                return result
            start_feet = ((start_eye[0], start_eye[1] - 1.62, start_eye[2]) if start_eye is not None
                          else self._follow_stop_feet(start))
            if start_feet is None:
                return result
            start_distance = math.dist(start_feet, follow_point)
            search_graph, ranks, previous, using_states, edits_by_arrival = follow_search
            best = best_state = None
            for state, rank in ranks.items():
                if should_pause is not None and should_pause():
                    yield expanded
                if expired is not None and expired():
                    return NavigationPlan(*args, "budget", expanded=expanded)
                cell, edits, _ = state if using_states else (state, _NO_EDITS, self.origin)
                if cell == start:
                    continue
                graph = search_graph._with_edits(edits, support) if using_states else search_graph
                stop = graph._follow_stop_feet(cell)
                if stop is None:
                    continue
                distance = math.dist(stop, follow_point)
                key = distance, rank.cost
                if distance < start_distance and (best is None or key < best):
                    best, best_state = key, state
            if best_state is not None:
                nodes, _, passages = yield from route_to(best_state, previous, using_states=using_states,
                                                         edits_by_arrival=edits_by_arrival)
                if expired is not None and expired():
                    return NavigationPlan(*args, "budget", expanded=expanded)
                _, cost = best
                follow_partial.append(NavigationPlan(*args, "partial", nodes, cost=cost, expanded=expanded,
                                                     passages=passages))
            return result

        # The caller may prefer one locally proved dig over global route cost.
        # This shares the original edited graph, not a separate executor.
        if (self.rules.prefer_adjacent_edit and isinstance(goal.goal, FootGoal)
                and stance is True and entry_edge is None and not tread_start and not traversal_start
                and can_edit and dig_enabled and self.rules.max_placements == 0
                and not (water or self.allow_parkour or can_use_passages or prove_across_windows
                         or self.rules._ordinary_steps_only or self.rules.allow_sprinting)
                and not (self.rules.allow_open_doors or self.rules.open_passages or self.rules.pressure_passages)
                and (limit is None or limit >= 2) and (expired is None or not expired())):
            adjacent = goal.goal.position
            dy = adjacent[1] - start[1]
            if (abs(adjacent[0] - start[0]) + abs(adjacent[2] - start[2]) == 1
                    and dy in (0, 1, -1) and self.in_bounds(adjacent)
                    and not (dy == 1 and (start, adjacent) in used_ascents)
                    and self.blocks._flat_stance(start) is True
                    and self.blocks._dry_full_support((start[0], start[1] - 1, start[2])) is True
                    and walk_edge(self, start, adjacent, first=True) is False):
                expanded += 1
                edited = self._edit_step(self, start, adjacent, _NO_EDITS, support, start_eye, can_dig,
                                         place_count, ascent_start, placement_boxes,
                                         clear_runout=dy == -1 and not self.allow_short_descent)
                if edited is not None and edited[2]:
                    updated, actions, _ = edited
                    graph = self._with_edits(updated, support)
                    # Restrict this first local shortcut to ordinary full
                    # blocks and single-block dig actions (no passage edits).
                    if (actions and len(updated.dug) == len(actions)
                            and all(action.kind == "dig" for action in actions)
                            and graph.blocks._flat_stance(adjacent) is True
                            and graph.blocks._dry_full_support((adjacent[0], adjacent[1] - 1, adjacent[2])) is True):
                        matches, faces = graph.check_goal(goal, adjacent)
                        if matches is True:
                            if expired is not None and expired():
                                return NavigationPlan(*args, "budget", expanded=expanded)
                            if should_pause is not None and should_pause():
                                yield expanded
                            if expired is not None and expired():
                                return NavigationPlan(*args, "budget", expanded=expanded)
                            cost = {0: walk, 1: up, -1: down}[dy] + len(actions) * edit_costs["dig"]
                            return NavigationPlan(*args, "found", (start, adjacent), faces, cost,
                                                  expanded + 1, actions)

        # Explicit feasible-first opt-in. A cheap column is only a proposal:
        # the existing complete edge and final goal checks must still accept it.
        if (not self.rules._ordinary_steps_only and self.rules.prefer_feasible_ordinary and near_bound is not None
                and stance is True and not (can_edit or water or can_use_passages
                     or prove_across_windows or preferred_exits or follow_point)
                and self.blocks._flat_stance(start, allow_vegetation=True) is True):
            rejected_edges = set()
            rejected_goals = set()
            known_columns = {start: True}
            verified_edges = set()
            missing_columns = {}
            frontier_candidates = {}
            observe_frontier = accept_terrain is not None and window_origins is not None
            cheap_expanded = 0
            radius = math.floor(near_bound.radius)

            def cheap_distance(cell):
                gx, gz = near_bound.position
                return max(0, abs(cell[0]-gx)-radius) + max(0, abs(cell[2]-gz)-radius)

            def requested_sections(missing):
                bounds = self.blocks._section_range(self.blocks.dimension_id)
                if bounds is None:
                    return frozenset()
                return frozenset(key for key in missing
                                 if bounds[0] <= key[1] < bounds[1]
                                 and not self.blocks._section_observed(key)
                                 and self.blocks._requestable_column(tuple(axis << 4 for axis in key)) is not None)

            def remember_frontier(source, neighbor, previous, missing):
                # Only a goal-directed unresolved edge is worth a request;
                # this is not permission to execute its cheap prefix.
                if (not observe_frontier or cheap_distance(neighbor) >= cheap_distance(source)
                        or not requested_sections(missing)):
                    return
                path = [source]
                while previous[path[-1]] is not None:
                    path.append(previous[path[-1]])
                path.reverse()
                key = (source, neighbor)
                old = frontier_candidates.get(key)
                if old is None or len(path) < len(old):
                    frontier_candidates[key] = tuple(path)

            def verified_cost(source, destination):
                dy = destination[1]-source[1]
                edge_cost = up if dy > 0 else down if dy < 0 else walk
                if (self.allow_parkour and dy in _PARKOUR_VERTICAL_COST
                        and not self.uses_tread(source,destination)
                        and not is_stair_ascent(source,destination)
                        and not is_stair_ascent(destination,source)):
                    edge_cost *= _PARKOUR_VERTICAL_COST[dy]
                return edge_cost

            for _ in range(6):
                queue = [(cheap_distance(start), 0, start)]
                previous_cheap = {start: None}
                distances = {start: 0}
                proposed = None
                while queue and cheap_expanded < 384:
                    if should_pause is not None and should_pause():
                        yield expanded
                    if (limit is not None and expanded >= limit) or (expired is not None and expired()):
                        return NavigationPlan(*args, "budget", expanded=expanded)
                    _, depth, cell = heappop(queue)
                    if depth != distances[cell]:
                        continue
                    expanded += 1
                    cheap_expanded += 1
                    if near_bound._contains_column(cell[::2]) and cell not in rejected_goals:
                        proposed = cell
                        break
                    x,y,z = cell
                    for dx,dz in _HORIZONTAL_STEPS:
                        for dy in ((0,1,-1) if self.allow_vertical else (0,)):
                            neighbor = (x+dx,y+dy,z+dz)
                            if ((cell,neighbor) in rejected_edges or not self.in_bounds(neighbor)
                                    or depth+1 >= distances.get(neighbor, float("inf"))):
                                continue
                            if neighbor not in known_columns:
                                if observe_frontier:
                                    with self.blocks._track_missing_sections() as missing:
                                        known_columns[neighbor] = self.blocks._flat_stance(
                                            neighbor, allow_vegetation=True)
                                    if known_columns[neighbor] is None and missing:
                                        missing_columns[neighbor] = frozenset(missing)
                                else:
                                    known_columns[neighbor] = self.blocks._flat_stance(neighbor, allow_vegetation=True)
                            if known_columns[neighbor] is not True:
                                if neighbor in missing_columns:
                                    remember_frontier(cell, neighbor, previous_cheap, missing_columns[neighbor])
                                continue
                            distances[neighbor] = depth+1
                            previous_cheap[neighbor] = cell
                            heappush(queue,(depth+1+cheap_distance(neighbor),depth+1,neighbor))
                if proposed is None:
                    break
                nodes = []
                cell = proposed
                while cell is not None:
                    nodes.append(cell)
                    cell = previous_cheap[cell]
                nodes.reverse()
                cost = Fraction(0)
                for source, destination_cell in pairwise(nodes):
                    if should_pause is not None and should_pause():
                        yield expanded
                    if (limit is not None and expanded >= limit) or (expired is not None and expired()):
                        return NavigationPlan(*args, "budget", expanded=expanded)
                    if (source,destination_cell) not in verified_edges:
                        expanded += 1
                        if observe_frontier:
                            with self.blocks._track_missing_sections() as missing:
                                edge = walk_edge(self, source, destination_cell, first=source == start)
                            if edge is None:
                                remember_frontier(source, destination_cell, previous_cheap, missing)
                        else:
                            edge = walk_edge(self, source, destination_cell, first=source == start)
                        if edge is not True:
                            rejected_edges.add((source,destination_cell))
                            break
                        verified_edges.add((source,destination_cell))
                    cost += verified_cost(source,destination_cell)
                else:
                    matches, faces = self.check_goal(goal, proposed, eye=start_eye if proposed == start else None,
                                                    visibility_standing=start_visibility_standing if proposed == start else None,
                                                    edge_pose=entry_edge is not None and proposed == start)
                    if expired is not None and expired():
                        return NavigationPlan(*args, "budget", expanded=expanded)
                    if matches is True:
                        return NavigationPlan(*args, "found", tuple(nodes), faces, cost, expanded)
                    rejected_goals.add(proposed)
            # A complete verified route wins without speculative reads. Otherwise
            # try only a few goal-directed frontiers, proving every prefix edge
            # and observing the unresolved boundary with the ordinary checks.
            for ((_, neighbor), prefix) in sorted(
                    frontier_candidates.items(),
                    key=lambda entry: (cheap_distance(entry[0][1]), len(entry[1]), entry[0]))[:6]:
                cost = Fraction(0)
                for source, destination_cell in pairwise((*prefix, neighbor)):
                    if should_pause is not None and should_pause():
                        yield expanded
                    if (limit is not None and expanded >= limit) or (expired is not None and expired()):
                        return NavigationPlan(*args, "budget", expanded=expanded)
                    if (source,destination_cell) in verified_edges:
                        edge = True
                        missing = ()
                    else:
                        expanded += 1
                        with self.blocks._track_missing_sections() as missing:
                            edge = walk_edge(self, source, destination_cell, first=source == start)
                        if edge is True:
                            verified_edges.add((source,destination_cell))
                    if edge is not True:
                        sections = requested_sections(missing)
                        if (edge is None and destination_cell == neighbor and sections
                                and accept_terrain(_TerrainFrontier(prefix,cost,sections))):
                            return NavigationPlan(*args, "unknown", expanded=expanded)
                        break
                    cost += verified_cost(source,destination_cell)
            # Fall through unchanged to the complete search. Its own ranking
            # and higher movement families remain available in the same budget.

        # Search verified dry and water edges together before considering edits
        # or routes that need more terrain observations.
        for optimistic, allow_edits in searches:
            if not optimistic and stance is None:
                continue
            if optimistic and (not uncertain or (partial is not None and not goal_in_window)):
                break
            if allow_edits and not callable(placement_boxes):
                placement_boxes = tuple(placement_boxes)
            using_states = allow_edits or can_use_passages
            search_graph = self
            if allow_edits and self.allow_parkour:
                search_graph = copy(self)
                search_graph.allow_parkour = False
                search_graph._parkour_chains = None
            moves = water_steps if water else steps
            if search_graph.allow_parkour and (not water or _PARKOUR_STRIDE not in _WATER_SPANS):
                moves = [*moves, (0, _PARKOUR_STRIDE, _PARKOUR_STRIDE * walk)]
            search_goal = terrain_goal if optimistic and terrain_goal is not None else goal
            # Bound horizontal travel with the cheapest cost per block in this search.
            cost_per_block = min(cost / stride for _, stride, cost in moves) if heuristic_xz is not None or composite_feet else 0
            if search_graph.allow_parkour:
                if self.allow_short_descent or entry_edge is not None:
                    cost_per_block = min(cost_per_block, (down + walk) / 2)
            elif self.allow_ladder:
                cost_per_block = min(cost_per_block, up / _LADDER_STRIDE, down / _LADDER_STRIDE)
            if near_bound is not None:
                # The accepted integer columns lie inside this Chebyshev square.
                # Diagonal entries move one Chebyshev unit; ordinary strides and
                # parkour chains cost at least the cheapest per-block move.
                near_radius = math.floor(near_bound.radius)
            if near_bound is not None or face_cells:
                # Chebyshev displacement is bounded by each stride, including
                # diagonal entries, side ladder approaches and parkour chains.
                # Extended water moves cost walk per column. Edits add cost.
                column_unit = min(cost / stride for _, stride, cost in moves)
                if search_graph.allow_ladder:
                    column_unit = min(column_unit, up / _LADDER_STRIDE, down / _LADDER_STRIDE)
            moves_per_direction = len(moves) + int(water) + 3 * max(0, self._ladder_max_y - self._ladder_min_y + 1)

            def neighbor_moves(graph, cell, dx, dz, entering):
                if dx and dz:
                    candidates = diagonal_entry_steps if entering else diagonal_drop
                elif entering:
                    candidates = entry_steps
                else:
                    yield from graph._moves_toward(cell, dx, dz, direction_moves(graph, cell, dx, dz), up, down, walk)
                    return
                x, y, z = cell
                for dy, stride, cost in candidates:
                    yield (x + stride * dx, y + dy, z + stride * dz), stride, cost

            def lower_bound(cell):
                if near_bound is not None:
                    gx, gz = near_bound.position
                    distance = max(abs(cell[0] - gx), abs(cell[2] - gz))
                    return column_unit * max(0, distance - near_radius)
                if face_cells:
                    return column_unit * min(max(abs(cell[0] - x), abs(cell[2] - z))
                                             for x, _, z in face_cells)
                if composite_feet:
                    return cost_per_block * min(abs(cell[0] - x) + abs(cell[2] - z) for x, z in composite_feet)
                if heuristic_xz is None:
                    return 0
                return cost_per_block * (abs(cell[0] - heuristic_xz[0]) + abs(cell[2] - heuristic_xz[1]))

            start_rank = _RouteRank(Fraction(0), None, -1)
            initial = (start, _NO_EDITS, self.origin) if using_states else start
            queue = [(lower_bound(start), start_rank, initial)]
            previous = {initial: None}
            ranks = {initial: start_rank}
            edits_by_arrival = {}
            unknown_steps = {}
            while queue:
                # All per-node terrain collectors have exited at this boundary.
                if should_pause is not None and should_pause():
                    yield expanded
                _, rank, state = heappop(queue)
                if rank is not ranks[state]:
                    continue
                if (limit is not None and expanded >= limit) or (expired is not None and expired()):
                    return NavigationPlan(*args, "budget", expanded=expanded)
                expanded += 1
                cell, edits, origin = state if using_states else (state, _NO_EDITS, self.origin)
                window = search_graph if origin == self.origin else search_graph._with_origin(origin)
                graph = window._with_edits(edits, support) if using_states else window
                is_start = state == initial
                entering = is_start and entry_edge is not None
                edge_start = ascent_start if is_start else None
                try:
                    track_goal = optimistic and accept_terrain is not None and not (edits.dug or edits.placed)
                    with self.blocks._track_missing_sections() if track_goal else nullcontext(()) as goal_missing:
                        matches, faces = graph.check_goal(
                            search_goal, cell, eye=start_eye if is_start else None,
                            visibility_standing=start_visibility_standing if is_start else None,
                            edge_pose=entering,
                        )
                        if track_goal and matches is None:
                            # Block-face goals resolve their target before testing the stance.
                            read_face_targets(search_goal, cell)
                    terrain_match = matches is not False
                    if (search_goal is not goal and not terrain_match
                            and (not optimistic_match or cell == required_foot)):
                        # An unobserved entity can keep the outcome unknown without justifying a request.
                        matches, _ = graph.check_goal(goal, cell, eye=start_eye if is_start else None,
                                                      visibility_standing=start_visibility_standing if is_start else None,
                                                      edge_pose=entering)
                except _VisibilityBudgetExhausted:
                    return NavigationPlan(*args, "budget", expanded=expanded)
                if not entering and edits == _NO_EDITS and cell == required_foot and matches is False:
                    # A different search window cannot give a conjunction a different required stance.
                    foot_unmatched = True
                    partial = None
                    clipped = unresolved_exit = False
                if optimistic and matches is not False:
                    if accept_terrain is None or (terrain_match and (yield from capture_frontier(
                            state, previous, ranks, using_states=using_states, goal_missing=goal_missing,
                    ))):
                        return (yield from finish_without_route("unknown"))
                    optimistic_match = True
                uncertain |= matches is None
                if (not optimistic and matches is True
                        and (not prove_across_windows or not require_edit or edits.dug or edits.placed)):
                    nodes, actions, passages = yield from route_to(state, previous, using_states=using_states,
                                                                    edits_by_arrival=edits_by_arrival, ranks=ranks)
                    return NavigationPlan(*args, "found", nodes, faces, rank.cost, expanded, actions, passages)
                x, y, z = cell
                recentered = None
                may_continue = ((not require_edit or edits.dug or edits.placed)
                                and (preferred_exits is None or preferred_exits.get(origin) == cell))
                distance = proof_metric(cell) if proof_metric is not None and may_continue else None
                # Before an edit receipt, ordinary search already had the chance to continue without edits.
                # A previously proved exit may be used after an edit when the suffix is still viable.
                progressing = distance is not None and distance < min(proof_start_distance, proof_metric(origin))
                # Permit up to four non-progressing centers in a verified
                # detour proof. Costs still dominate the same (cell, edits,
                # origin) state; actual movement takes only its proved prefix.
                detour_step = detour and distance is not None and distance >= proof_metric(origin)
                can_handoff = (distance is not None and (
                    (cell not in window_origins and progressing)
                    or (detour and (not detour_step or rank.detours < 4))))
                for i, (dx, dz) in enumerate(_ENTRY_STEPS if entering else directions):
                    for j, (neighbor, stride, cost) in enumerate(neighbor_moves(graph, cell, dx, dz, entering)):
                        dy = neighbor[1] - y
                        if dy == 1 and (cell, neighbor) in used_ascents:
                            continue
                        next_state = (neighbor, edits, origin) if using_states else neighbor
                        if (graph.allow_parkour and stride == 1 and dy in _PARKOUR_VERTICAL_COST
                                and not graph.uses_tread(cell, neighbor)
                                and not is_stair_ascent(cell, neighbor) and not is_stair_ascent(neighbor, cell)):
                            # Compare the ordinary lip / rise and settling time with a proved level chain.
                            cost *= _PARKOUR_VERTICAL_COST[dy]
                        if self.rules._ordinary_steps_only:
                            extra = graph._region_step_cost(cell, neighbor)
                            if extra is None:
                                continue
                            cost += extra
                        candidate = rank.cost + cost
                        can_edit_step = (not entering and not (dx and dz) and allow_edits and can_edit and stride == 1
                                         and (dy in (0, 1) or (dy == -1 and dig_enabled)))
                        can_open = not entering and (neighbor in pressure_doors or graph.possible_passage_click(neighbor))
                        can_take_exit = can_handoff and graph._window_clips_edge(cell, neighbor, dx, dz)
                        old_rank = ranks.get(next_state)
                        move = i * moves_per_direction + j
                        if not (can_edit_step or can_take_exit or can_open) and old_rank is not None and candidate > old_rank.cost:
                            continue
                        next_rank = _RouteRank(candidate, rank, move, rank.openings, rank.detours)
                        ranked = old_rank is None or next_rank < old_rank
                        if not (ranked or can_edit_step or can_take_exit or can_open):
                            continue
                        edge = walk_edge(graph, cell, neighbor, first=is_start)
                        uncertain |= edge is None
                        if (edge is None and accept_terrain is not None and not optimistic and not allow_edits
                                and (not goal_in_window or any(
                                    plate == neighbor for plate, _ in self.rules.pressure_passages
                                ))):
                            unknown_steps[state, neighbor] = cell
                        actions = ()
                        if edge is False and can_open:
                            opened = window._passage_step(graph, cell, neighbor, edits, support,
                                                          start_eye if is_start else None, edge_start)
                            uncertain |= opened is not None and not opened[2]
                            if opened is not None and (optimistic or opened[2]):
                                updated, action, confirmed_opening = opened
                                edge = True if confirmed_opening else None
                                actions = (action,)
                                next_state = neighbor, updated, origin
                                next_rank = _RouteRank(candidate, rank, move, rank.openings + 1)
                                old_rank = ranks.get(next_state)
                                ranked = old_rank is None or next_rank < old_rank
                        if edge is False and can_take_exit:
                            exit_edge = walk_edge(graph, cell, neighbor, first=is_start, bounded=False)
                            uncertain |= exit_edge is None
                            if exit_edge is True:
                                if recentered is None:
                                    recentered = graph._with_origin(cell)
                                # The same exit must also fit the new window.
                                if walk_edge(recentered, cell, neighbor, first=is_start) is True:
                                    edge = True
                                    next_state = neighbor, edits, cell
                                    if detour_step:
                                        next_rank = replace(next_rank, detours=rank.detours + 1)
                                    old_rank = ranks.get(next_state)
                                    ranked = old_rank is None or next_rank < old_rank
                        if edge is False and can_edit_step:
                            eye = start_eye if is_start else None
                            edited = window._edit_step(graph, cell, neighbor, edits, support, eye, can_dig,
                                                       place_count, edge_start, placement_boxes,
                                                       clear_runout=dy == -1 and not graph.allow_short_descent)
                            if dy == -1 and graph.allow_short_descent and (edited is None or not edited[2]):
                                # A bounded descent can keep an observed wall beyond the landing.
                                extended = window._edit_step(graph, cell, neighbor, edits, support, eye, can_dig,
                                                             place_count, edge_start, placement_boxes, clear_runout=True)
                                if extended is not None and (edited is None or extended[2]):
                                    edited = extended
                            if edited is None:
                                continue
                            updated, actions, edit_confirmed = edited
                            uncertain |= not edit_confirmed
                            if not edit_confirmed and not optimistic:
                                continue
                            candidate += sum(edit_costs[action.kind] for action in actions)
                            next_state = neighbor, updated, origin
                            next_rank = _RouteRank(candidate, rank, move, rank.openings)
                            old_rank = ranks.get(next_state)
                            ranked = old_rank is None or next_rank < old_rank
                        elif edge is False or (edge is None and not optimistic):
                            continue
                        if not ranked:
                            continue
                        if actions:
                            edits_by_arrival[next_state] = actions
                        elif using_states:
                            edits_by_arrival.pop(next_state, None)
                        previous[next_state] = state
                        ranks[next_state] = next_rank
                        heappush(queue, (candidate + lower_bound(neighbor), next_rank, next_state))
                if not entering and allow_edits and place_count:
                    tower = window._tower_step(graph, cell, edits, support, place_count, placement_boxes,
                                               start_eye if is_start else None)
                    if tower is not None:
                        neighbor, updated, action = tower
                        next_state = neighbor, updated, origin
                        candidate = rank.cost + up + edit_costs["place"]
                        next_rank = _RouteRank(candidate, rank, len(_ENTRY_STEPS) * moves_per_direction, rank.openings)
                        if next_state not in ranks or next_rank < ranks[next_state]:
                            edits_by_arrival[next_state] = (action,)
                            previous[next_state] = state
                            ranks[next_state] = next_rank
                            heappush(queue, (candidate + lower_bound(neighbor), next_rank, next_state))
                if not entering and not allow_edits and graph._parkour_chains is not None:
                    target_chain = {}
                    best_cost = None
                    short_floor = rank.cost + lower_bound(cell) + walk
                    adaptive_floor = short_floor + walk
                    if isinstance(destination, FootGoal):
                        target_state = (destination.position, edits, origin) if using_states else destination.position
                        incumbent = ranks.get(target_state)
                        best_cost = None if incumbent is None else incumbent.cost
                        if best_cost is None or best_cost > short_floor:
                            target_chain = graph.parkour_chains(cell, expired, adaptive=False,
                                                                destination=destination.position)
                        if not target_chain and (best_cost is None or best_cost > adaptive_floor):
                            target_chain = graph.parkour_chains(cell, expired, destination=destination.position)
                        if target_chain:
                            nx, _, nz = destination.position
                            drive = target_chain[destination.position].second_drive_limit
                            direct_cost = rank.cost + (abs(nx - x) + abs(nz - z) + (1 if drive == 1 else 2)) * walk
                            best_cost = direct_cost if best_cost is None else min(best_cost, direct_cost)
                    if best_cost is None or best_cost > adaptive_floor:
                        chains = graph.parkour_chains(cell, expired)
                    elif best_cost >= short_floor:
                        chains = graph.parkour_chains(cell, expired, adaptive=False)
                    else:
                        chains = {}
                    if expired is not None and expired():
                        return NavigationPlan(*args, "budget", expanded=expanded)
                    if target_chain and destination.position not in chains:
                        chains = chains | target_chain
                    for i, (neighbor, chain) in enumerate(chains.items()):
                        steps_to_landing = abs(neighbor[0] - x) + abs(neighbor[2] - z)
                        candidate = rank.cost + (steps_to_landing + (1 if chain.second_drive_limit == 1 else 2)) * walk
                        next_state = (neighbor, edits, origin) if using_states else neighbor
                        next_rank = _RouteRank(candidate, rank, len(_ENTRY_STEPS) * moves_per_direction + i, rank.openings)
                        if next_state not in ranks or next_rank < ranks[next_state]:
                            edits_by_arrival.pop(next_state, None)
                            previous[next_state] = state
                            ranks[next_state] = next_rank
                            heappush(queue, (candidate + lower_bound(neighbor), next_rank, next_state))
            # The first fully confirmed pass has every reachable no-edit state.
            # Keep its native predecessors for follow without probing all the
            # stopping poses on the way to an otherwise complete route.
            if follow_point is not None and not optimistic and not allow_edits:
                follow_search = search_graph, ranks, previous, using_states, edits_by_arrival
            if prove_across_windows:
                return NavigationPlan(*args, "unknown" if uncertain else "unreachable", expanded=expanded)
            if window_origins is None or foot_unmatched or partial is not None or (allow_edits and not optimistic):
                continue
            if expired is not None and expired():
                return NavigationPlan(*args, "budget", expanded=expanded)
            if distance_to_goal is None:
                metric_goal = terrain_goal or goal
                origin_distance = self._window_metric(metric_goal)
                distance_to_goal = (origin_distance if start == self.origin
                                    else self._window_metric(metric_goal, start=start))
            if distance_to_goal is None or origin_distance is None:
                continue
            origin_limit = origin_distance(self.origin)
            progress_limit = min(distance_to_goal(self.origin), distance_to_goal(start))
            # A bounded search may stop at an otherwise usable edge. Check its
            # observed geometry without adding the edge to the route.
            best = best_state = None
            unknown_exits = []
            side_clipped = []
            side_observation = (not optimistic and not allow_edits and stance is True
                                and accept_terrain is not None and self.rules.prefer_feasible_ordinary
                                and isinstance(goal.goal, FootGoal) and not self._in_horizontal_bounds(goal.goal.position)
                                and not (self.rules.allow_open_doors or self.rules.open_passages
                                         or self.rules.pressure_passages or self.rules.allow_swimming
                                         or self.rules.max_digs or self.rules.max_placements))
            for state, rank in ranks.items():
                if should_pause is not None and should_pause():
                    yield expanded
                if expired is not None and expired():
                    return NavigationPlan(*args, "budget", expanded=expanded)
                cell, edits, _ = state if using_states else (state, _NO_EDITS, self.origin)
                if edits.dug or edits.placed:
                    continue
                if optimistic and not edits.opened and cell in confirmed:
                    continue
                y = cell[1]
                distance = distance_to_goal(cell)
                graph = search_graph._with_edits(edits, support) if using_states else search_graph
                first = state == initial
                entering = entry_edge is not None and first
                for dx, dz in _ENTRY_STEPS if entering else directions:
                    for neighbor, _, _ in neighbor_moves(graph, cell, dx, dz, entering):
                        dy = neighbor[1] - y
                        if (dy == 1 and (cell, neighbor) in used_ascents
                                or not graph._window_clips_edge(cell, neighbor, dx, dz)
                                or walk_edge(graph, cell, neighbor, first=first) is not False):
                            continue
                        exit_edge = walk_edge(graph, cell, neighbor, first=first, bounded=False)
                        if exit_edge is False:
                            continue
                        if optimistic or exit_edge is None:
                            if self.rules.search_radius > 0:
                                unresolved_exit |= not optimistic or distance_to_goal(neighbor) < progress_limit
                                if accept_terrain is not None and not allow_edits:
                                    candidate = (distance_to_goal(neighbor), rank.cost, cell, neighbor, state)
                                    if candidate[0] < progress_limit:
                                        unknown_exits.append(candidate)
                                    elif (side_observation and abs(dy) <= 1
                                          and abs(neighbor[0] - cell[0]) + abs(neighbor[2] - cell[2]) == 1
                                          and graph.walk_stance(cell) is True):
                                        # The clipped edge is outside the bounded
                                        # unknown_steps collection, but its source
                                        # is a verified stance in this window.
                                        side_clipped.append(candidate)
                        else:
                            clipped = True
                            # Mid-window replans must also pass the origin-only execution recheck.
                            if (distance < progress_limit and cell not in window_origins
                                    and (start == self.origin or origin_distance(cell) < origin_limit)):
                                candidate = (distance, rank.cost, rank.openings, cell)
                                if best is None or candidate < best:
                                    best = candidate
                                    best_state = state
            if best is not None:
                _, cost, _, _ = best
                nodes, _, passages = yield from route_to(best_state, previous, using_states=using_states,
                                                          edits_by_arrival=edits_by_arrival)
                partial = nodes, cost, passages
            else:
                for (state, neighbor), cell in unknown_steps.items():
                    if should_pause is not None and should_pause():
                        yield expanded
                    distance = distance_to_goal(neighbor)
                    if distance < progress_limit:
                        unknown_exits.append((distance, ranks[state].cost, cell, neighbor, state))
                accepted = False
                for _, _, _, neighbor, state in sorted(unknown_exits, key=lambda item: item[:4]):
                    if (yield from capture_frontier(state, previous, ranks, using_states=using_states,
                                                    exit_to=neighbor)):
                        accepted = True
                        if not goal_in_window:
                            return (yield from finish_without_route("unknown"))
                        break
                # A usable detour can begin sideways or uphill. Only examine
                # first unknown edges from the verified graph, without movement.
                if not accepted and side_observation:
                    sides = ((distance_to_goal(neighbor), ranks[state].cost, cell, neighbor, state)
                             for (state, neighbor), cell in unknown_steps.items()
                             if distance_to_goal(neighbor) >= progress_limit)
                    for _, _, _, neighbor, state in sorted(sides, key=lambda item: item[:4])[:32]:
                        if expired is not None and expired():
                            return NavigationPlan(*args, "budget", expanded=expanded)
                        if (yield from capture_frontier(state, previous, ranks, using_states=using_states,
                                                        exit_to=neighbor, observation_only=True)):
                            return (yield from finish_without_route("unknown"))
                    # Preserve existing in-window observation priority. A
                    # sideways clipped edge can only request actual terrain;
                    # never adopt its unknown direction as a route.
                    for _, _, _, neighbor, state in sorted(side_clipped, key=lambda item: item[:4])[:32]:
                        if expired is not None and expired():
                            return NavigationPlan(*args, "budget", expanded=expanded)
                        if (yield from capture_frontier(state, previous, ranks, using_states=using_states,
                                                        exit_to=neighbor, observation_only=True,
                                                        clipped_observation=True)):
                            return (yield from finish_without_route("unknown"))
            if not optimistic:
                confirmed = ({cell for cell, edits, _ in ranks if not edits.opened} if using_states else ranks.keys())
        if partial is not None:
            nodes, cost, passages = partial
            return NavigationPlan(*args, "partial", nodes, cost=cost, expanded=expanded, passages=passages)
        status = "unknown" if optimistic_match or unresolved_exit else "range_limited" if clipped else "unreachable"
        return (yield from finish_without_route(status))
