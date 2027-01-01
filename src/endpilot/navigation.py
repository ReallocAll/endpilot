"""Immutable goals and bounded planning over observed standing positions."""

from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from itertools import pairwise
import math
import re
from typing import Literal
from uuid import UUID

from .block_location import _cell
from .simulation import (
    _GROUND_FRICTION, _JUMP_TAKEOFF_SPEED,
    _jump_step,
    _manual_acceleration,
)
from .block_raycast import (
    OutlineObservation, _validate_distance,
)
from .blocks import (
    FACE_OFFSETS, BlockUpdate,
)




Cell = tuple[int, int, int]
Point = tuple[float, float, float]
type _OutlineAt = Callable[[Cell], OutlineObservation]
_STANDING_HEAD_HEIGHT = 1.52
_HORIZONTAL_STEPS = ((0, 1), (1, 0), (0, -1), (-1, 0))
_ENTRY_STEPS = _HORIZONTAL_STEPS + ((1, 1), (1, -1), (-1, 1), (-1, -1))
_HORIZONTAL_FACES = {offset: face for face, offset in FACE_OFFSETS.items() if offset[1] == 0}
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
class BoxGoal:
    """Reach any verified feet cell in an inclusive integer volume."""

    lower: Cell
    upper: Cell

    def __post_init__(self):
        lower, upper = _cell(self.lower), _cell(self.upper)
        if any(low > high for low, high in zip(lower, upper, strict=True)):
            raise ValueError("expected nonempty feet-cell bounds")
        object.__setattr__(self, "lower", lower)
        object.__setattr__(self, "upper", upper)

    def _distance_squared(self, cell: Cell) -> int:
        return sum(max(low - value, 0, value - high) ** 2
                   for value, low, high in zip(cell, self.lower, self.upper, strict=True))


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


def _center_faces(faces: tuple[int, ...] | None) -> tuple[int, ...] | None:
    if faces is None:
        return None
    faces = tuple(faces)
    if not faces or any(type(face) is not int or not 0 <= face <= 5 for face in faces):
        raise ValueError("expected one or more block faces from 0 to 5")
    return tuple(dict.fromkeys(faces))


@dataclass(frozen=True, slots=True)
class BlockInteractionGoal:
    """Stand where a supported face sample first hits the requested block in range."""

    position: Cell
    max_distance: float = 5.0
    use_block: bool = False
    center_faces: tuple[int, ...] | None = field(default=None, kw_only=True)

    def __post_init__(self):
        object.__setattr__(self, "position", _cell(self.position))
        distance = float(self.max_distance)
        _validate_distance(distance)
        object.__setattr__(self, "max_distance", distance)
        object.__setattr__(self, "center_faces", _center_faces(self.center_faces))


@dataclass(frozen=True, slots=True)
class BlockPlacementGoal:
    """Stand where a clear ray hits a full cube's face adjoining the air destination."""

    destination: Cell
    max_distance: float | None = None
    center_faces: tuple[int, ...] | None = field(default=None, kw_only=True)

    def __post_init__(self):
        object.__setattr__(self, "destination", _cell(self.destination))
        if self.max_distance is not None:
            distance = float(self.max_distance)
            _validate_distance(distance)
            object.__setattr__(self, "max_distance", distance)
        object.__setattr__(self, "center_faces", _center_faces(self.center_faces))


@dataclass(frozen=True, slots=True)
class _EntityGoal:
    """Bind the same identity evidence for proximity and sight."""

    entity_id: int
    expected_actor_type: str | None = field(default=None, kw_only=True)
    expected_player_uuid: str | UUID | None = field(default=None, kw_only=True)

    def __post_init__(self):
        if not isinstance(self.entity_id, int) or self.entity_id == 0:
            raise ValueError("expected a nonzero actor unique ID")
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
class EntityNearGoal(_EntityGoal):
    """Stand near a supported actor by unique ID, optionally verifying identity."""

    radius: float

    def __post_init__(self):
        _EntityGoal.__post_init__(self)
        object.__setattr__(self, "radius", _radius(self.radius))


@dataclass(frozen=True, slots=True)
class EntityVisibilityGoal(_EntityGoal):
    """Stand within range of a feet-relative aim point with a clear block ray."""

    aim_offset: Point = field(kw_only=True)
    max_distance: float = field(kw_only=True)

    def __post_init__(self):
        _EntityGoal.__post_init__(self)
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


# Membership depends on the feet cell alone, without a moving target or interaction.
_CellGoal = FootGoal | BoxGoal | XZGoal | NearXZGoal | YGoal

type NavigationGoal = (
    _CellGoal | NearGoal | BlockFaceGoal | BlockInteractionGoal |
    BlockPlacementGoal | EntityNearGoal | EntityVisibilityGoal | AnyGoal | AllGoal
)


def _goal_group(values):
    values = tuple(values)
    if not values:
        raise ValueError("a composite goal needs at least one child")
    for value in values:
        _require_goal(value)
    return values


def _matches_by_cell(goal: NavigationGoal) -> bool:
    """For an ordinary standing pose, the cell alone decides membership."""
    if isinstance(goal, (AnyGoal, AllGoal)):
        return all(map(_matches_by_cell, goal.goals))
    return isinstance(goal, _CellGoal)


def _singleton_goal(goal: NavigationGoal) -> NavigationGoal:
    while isinstance(goal, (AllGoal, AnyGoal)) and len(goal.goals) == 1:
        goal = goal.goals[0]
    return goal


def _constrained_click(goal: NavigationGoal) -> tuple[FootGoal | BlockFaceGoal | None, BlockInteractionGoal | None]:
    """A static click, optionally constrained to exact feet or its own block face."""
    if isinstance(goal, BlockInteractionGoal):
        return None, goal
    if isinstance(goal, AllGoal) and len(goal.goals) == 2:
        constraint, interaction = goal.goals
        if isinstance(constraint, BlockInteractionGoal):
            interaction, constraint = constraint, interaction
        if isinstance(interaction, BlockInteractionGoal) and (
            isinstance(constraint, FootGoal)
            or (isinstance(constraint, BlockFaceGoal) and constraint.position == interaction.position)
        ):
            return constraint, interaction
    return None, None


def _require_goal(goal) -> None:
    if not isinstance(goal, NavigationGoal.__value__):
        raise TypeError("expected a navigation goal")


@dataclass(frozen=True, slots=True)
class NavigationCosts:
    """Positive costs for directed standing steps and authorized edits.

    Digging adds dig_tick for each estimated mining tick. Set it to zero for fixed costs.
    A gap jump costs two walks. A dry ledge drop costs one downward step per block.
    A ladder traversal costs one upward or downward step per rung.
    A water crossing costs walk + water_penalty per column of horizontal displacement.
    """

    walk: float = 1.0
    up: float = 1.0
    down: float = 1.0
    dig: float = 8.0
    place: float = 4.0
    dig_tick: float = 0.25
    water_penalty: float = 0.0

    def __post_init__(self):
        for name in ("dig_tick", "water_penalty"):
            rate = float(getattr(self, name))
            if not math.isfinite(rate) or rate < 0:
                raise ValueError(f"{name} must be finite and nonnegative")
            object.__setattr__(self, name, rate)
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
        x, y, z = source
        end_x, end_y, end_z = destination
        dx, dy, dz = end_x - x, end_y - y, end_z - z
        # Keep sum's floating-point rounding at tangencies without building
        # several generator expressions per region and candidate step.
        length2 = sum((dx * dx, dy * dy, dz * dz))
        if length2 == 0.:
            return math.dist(self.center, source) <= self.radius
        cx, cy, cz = self.center
        projection = sum(((cx - x) * dx, (cy - y) * dy, (cz - z) * dz))
        t = max(0., min(1., projection / length2))
        nearest = (x + t * dx, y + t * dy, z + t * dz)
        return math.dist(self.center, nearest) <= self.radius



EditPolicy = Literal["avoid", "cost", "adjacent"]
_DEFAULT_SUPPORT_BLOCKS = ("minecraft:dirt", "minecraft:cobblestone")


@dataclass(frozen=True, slots=True)
class NavigationRules:
    """Search bounds, action permissions, and optional edit limits.

    Goal navigation can advance its horizontal search window after confirmed progress.
    The vertical bounds remain relative to the initial feet height.
    max_expansions also sets a separate limit on entity visibility ray cells.
    By default walking and crossing water have the same cost per column.
    Swimming supports straight crossings and one right-angle turn in
    deep still water with supported banks and a shallow or level exit.
    By default an observed route without edits takes priority. The cost
    policy ranks walks and permitted local edits in one queue. The adjacent
    policy tries an explicitly requested local dig before general search.
    For adjacent FootGoal alternatives, this preference tries open steps
    first, then dig steps, in the supplied order within each group.
    edit_heuristic_weight above one prioritizes progress during edit search
    and may return a more expensive route. It never changes action costs.
    detour_heuristic_weight makes the same tradeoff only in the fallback
    search for a complete dry path around an obstacle across windows.
    It governs both the walk-only pass and the retry with permitted edits.
    None edit limits impose no caller cap. A zero limit or an empty digging
    allowlist disables the corresponding action. Protected block positions
    cannot be dug. Default support materials are dirt and cobblestone. Use
    None to select any verified support material from actual inventory.
    max_ledge_drop caps multi-block dry ledge descents. It does not
    limit ordinary one-block steps, parkour or ladders.
    Set allow_tower to False to exclude same-column jump placements while
    retaining other permitted placements.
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
    Both modes can sprint along selected straight dry steps when permitted.
    A hard region touching the sprint or braking corridor prevents sprinting.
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
    edit_policy: EditPolicy = "avoid"
    allow_tower: bool = True
    edit_heuristic_weight: float = 1.0
    detour_heuristic_weight: float = 3.0
    max_ledge_drop: int | None = None

    def __post_init__(self):
        if self.max_ledge_drop is not None and (type(self.max_ledge_drop) is not int or self.max_ledge_drop < 0):
            raise ValueError("max_ledge_drop must be a nonnegative integer or None")
        for name in ("search_radius", "vertical_radius", "max_expansions"):
            value = getattr(self, name)
            if not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        for name in ("edit_heuristic_weight", "detour_heuristic_weight"):
            weight = getattr(self, name)
            if type(weight) not in (float, int) or not 1 <= weight < math.inf:
                raise ValueError(f"{name} must be finite and at least one")
        if self.edit_policy not in ("avoid", "cost", "adjacent"):
            raise ValueError("edit_policy must be avoid, cost or adjacent")
        if not isinstance(self.costs, NavigationCosts):
            raise TypeError("expected NavigationCosts")
        for name in ("allow_swimming", "allow_sprinting", "allow_parkour", "allow_open_doors",
                     "prefer_feasible_ordinary", "preserve_ordinary_route", "allow_tower"):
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
                                          or self.allow_swimming or self.allow_parkour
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

    @staticmethod
    def _ordinary_step(source: Cell, destination: Cell) -> bool:
        return (max(abs(a - b) for a, b in zip(source, destination, strict=True)) <= 1
                and (source == destination or source[::2] != destination[::2]))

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


def _collection_rules(rules: NavigationRules | None, radius: int = 8) -> NavigationRules:
    """A collection grants mining of its selected block only, never route edits."""
    if rules is None:
        return NavigationRules(search_radius=int(radius), max_digs=0, max_placements=0)
    if not isinstance(rules, NavigationRules):
        raise TypeError("expected NavigationRules")
    if (rules.max_digs != 0 or rules.max_placements != 0 or rules.allow_open_doors
            or rules.open_passages or rules.pressure_passages):
        raise ValueError("collection routes require zero edit limits and no passage actions")
    return rules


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
class NavigationEditReceipt:
    """Observed effect of an edit offered for submission by this navigation.

    Unconfirmed means the edit may have taken effect. A confirmed effect
    is historical and does not certify current terrain, input release or
    arrival. Planned edits that never reached submission are omitted.
    """

    edit: NavigationEdit
    dimension_id: int
    effect: Literal["confirmed", "unconfirmed"]


@dataclass(frozen=True, slots=True)
class NavigationPassage:
    """A conditional empty-hand opening from a known stance."""

    stance: Cell
    position: Cell
    runtime_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class NavigationPlan:
    """Read-only route snapshot with conditional edits and reusable dimension-bound rules.

    Each water_turns entry is (start bank, turn column, destination).
    The turn guides steering within one edge. A shallow arrival can
    stop there to turn, but cannot use it as an intermediate goal.
    """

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
    reused: bool = field(default=False, kw_only=True, compare=False)
    shelf_exit: Cell | None = field(default=None, kw_only=True)
    water_turns: tuple[tuple[Cell, Cell, Cell], ...] = field(default=(), kw_only=True)

    def __post_init__(self):
        # A sliced route must not expose corners outside its remaining edges.
        if self.water_turns:
            edges = set(pairwise(self.nodes))
            object.__setattr__(self, "water_turns", tuple(
                turn for turn in self.water_turns if (turn[0], turn[2]) in edges))

    def _accepts_goal(self, selected: NavigationGoal) -> bool:
        """A cell-only search can commit to its witnessed endpoint across replans."""
        goal = self.goal
        return (selected == goal or isinstance(goal, AnyGoal) and selected in goal.goals
                or isinstance(selected, FootGoal) and selected.position == self.endpoint
                and self.status == "found" and _matches_by_cell(goal))

    def _permits_edit_replay(self, goal: NavigationGoal) -> bool:
        """Static eligibility only. The graph must reprice and verify the endpoint."""
        return (self.status == "found" and not self.passages and self.goal == goal
                and _matches_by_cell(goal))

    def _partial_walk(self) -> bool:
        return (self.status == "partial" and len(self.nodes) > 1
                and not self.edits and _matches_by_cell(self.goal))

    @property
    def endpoint(self) -> Cell | None:
        return self.nodes[-1] if self.nodes else None


@dataclass(frozen=True, slots=True, init=False)
class InteractionTargets:
    """Search (block, standing cell) pairs together and narrow to a matched branch."""

    goal: AllGoal | AnyGoal

    def __init__(self, pairs: Iterable[tuple[Cell, Cell]], *, max_distance: float = 5.0,
                 use_block: bool = False):
        branches = tuple(dict.fromkeys(
            AllGoal((FootGoal(stand), BlockInteractionGoal(block, max_distance, use_block)))
            for block, stand in pairs
        ))
        object.__setattr__(self, "goal", branches[0] if len(branches) == 1 else AnyGoal(branches))

    def matches(self, plan: NavigationPlan, *, protect_supports: bool = False
                ) -> tuple[tuple[AllGoal, BlockInteractionMatch], ...]:
        """Return matched branches in input order, optionally excluding blocks below route nodes."""
        if plan.status != "found" or not plan.nodes or plan.goal != self.goal:
            return ()
        hits = {m.position: m for m in plan.matches if isinstance(m, BlockInteractionMatch) and 0 <= m.face <= 5}
        supports = {(x, y - 1, z) for x, y, z in plan.nodes} if protect_supports else set()
        branches = self.goal.goals if isinstance(self.goal, AnyGoal) else (self.goal,)
        choices = []
        for branch in branches:
            foot, interaction = branch.goals
            hit = hits.get(interaction.position)
            if foot.position == plan.endpoint and hit is not None and hit.position not in supports:
                choices.append((branch, hit))
        return tuple(choices)


@dataclass(frozen=True, slots=True)
class NavigationResult:
    """An execution outcome, submitted moving frames and final block faces.

    A rejected terrain edit carries the known denial in reason. An unconfirmed
    mining release can retain the matching historical break receipt from
    this action. That receipt does not establish release or arrival.
    An unconfirmed input release is independent of the primary reason and
    frame count: a transport may have accepted a frame before its await ended.
    """

    status: Literal["reached", "unknown", "unreachable", "range_limited", "budget", "stopped", "rejected"]
    frames: int
    expanded: int = 0
    stand_position: Cell | None = None
    matches: tuple[BlockFaceMatch, ...] = ()
    reason: str | None = None
    mining_release_unconfirmed: bool = field(default=False, kw_only=True, compare=False)
    break_receipt: BlockUpdate | None = field(default=None, kw_only=True, compare=False)
    edit_receipts: tuple[NavigationEditReceipt, ...] = field(default=(), kw_only=True, compare=False)
    input_release_unconfirmed: bool = field(default=False, kw_only=True, compare=False)
    # Includes neutral input and rejected sends. None when the owner did
    # not establish a complete interval, never inferred from frames.
    input_attempted: bool | None = field(default=None, kw_only=True, compare=False)
    movement_attempted: bool | None = field(default=None, kw_only=True, compare=False)
    # Navigation-budget charges include uncertain handoffs and accounted edits;
    # the handoff counts exclude unbilled cleanup and differ from confirmed frames.
    charged_ticks: int | None = field(default=None, kw_only=True, compare=False)
    input_frames_handed_off: int | None = field(default=None, kw_only=True, compare=False)
    movement_frames_handed_off: int | None = field(default=None, kw_only=True, compare=False)
    # Actual release frames are independent of whether they consumed a
    # business allowance. Only charged releases after its exhaustion are
    # extra cleanup ticks; charged_ticks remains the sum.
    release_frames_handed_off: int | None = field(default=None, kw_only=True, compare=False)
    budget_ticks_charged: int | None = field(default=None, kw_only=True, compare=False)
    cleanup_ticks_charged: int | None = field(default=None, kw_only=True, compare=False)

    @property
    def release_failure(self) -> str | None:
        """First outstanding release. Both flags remain available independently."""
        if self.mining_release_unconfirmed is not False:
            return "mining_release_unconfirmed"
        if self.input_release_unconfirmed is not False:
            return "input_release_unconfirmed"
        return None

    @property
    def edit_effect_unconfirmed(self) -> bool:
        """At least one submitted terrain change still needs reconciliation."""
        return any(receipt.effect != "confirmed" for receipt in self.edit_receipts)

    @property
    def arrived(self) -> bool:
        """Route completion with released controls. Interaction still needs a current stance."""
        return (self.status == "reached" and self.reason is None
                and self.release_failure is None and not self.edit_effect_unconfirmed)

    @property
    def stop_reason(self) -> str | None:
        if self.status == "stopped" or self.reason == "navigation_stopped":
            return self.reason or self.status
        return None

    @property
    def stop_confirmed(self) -> bool:
        """The monitored move stopped or finished with controls released."""
        return (self.release_failure is None
                and self.status in ("stopped", "reached") and self.reason in (None, "navigation_stopped"))

    @property
    def hold_reason(self) -> str | None:
        """A follow-up needs more evidence. A zero frame count cannot exclude a send."""
        if self.release_failure:
            return self.release_failure
        if self.edit_effect_unconfirmed:
            return self.reason or "edit_effect_unconfirmed"
        if not self.arrived and (
            self.status == "reached" or self.frames != 0
            or self.input_attempted is True and self.movement_attempted is not False
            or self.reason in ("input_release_unconfirmed", "effect_unobserved", "prefix_effect_unobserved")
        ):
            return self.reason or "navigation_effect_unconfirmed"
        return None

    @property
    def motion_outcome(self) -> Literal[
        "hold", "arrival", "not_started", "released_budget", "released_stance_refusal", "released_range_limit"
    ]:
        """Evidence for ordinary movement. Released partial travel permits observation only."""
        if self.release_failure or self.break_receipt is not None or self.edit_effect_unconfirmed:
            return "hold"
        if self.arrived:
            return "arrival"
        if self.input_attempted is False and self.frames == 0 and self.hold_reason is None:
            return "not_started"
        if (type(self.frames) is int and self.frames > 0
                and self.input_attempted is True and self.movement_attempted is True):
            if self.status == "budget" and self.reason is None:
                return "released_budget"
            if self.status == "range_limited" and self.reason is None and not self.edit_receipts:
                return "released_range_limit"
            if self.status in ("unknown", "unreachable") and self.reason == "stance_unavailable":
                return "released_stance_refusal"
        return "hold"

    @property
    def released_partial(self) -> bool:
        return self.motion_outcome in ("released_budget", "released_stance_refusal", "released_range_limit")


@dataclass(frozen=True, slots=True)
class NavigationEvent:
    """An observation from one execution of the requested navigation goal."""

    kind: Literal["started", "plan", "invalidated", "recovery", "transition_completed", "passage", "finished"]
    goal: NavigationGoal
    plan: NavigationPlan | None = None
    adopted: bool | None = None
    reason: Literal["position_changed", "stance_unavailable", "edge_unavailable", "goal_unmatched",
                    "dimension_changed", "cancelled", "error"] | None = None
    result: NavigationResult | None = None
    passage: NavigationPassage | None = None
    passage_phase: Literal["opened", "passed", "restored", "restore_unknown", "external_change", "open_unknown"] | None = None
