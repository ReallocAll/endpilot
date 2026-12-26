"""Player position observations and a minimal server-authoritative walking input."""

import asyncio
import math
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, closing, nullcontext
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
from itertools import islice, pairwise
from struct import pack, unpack
from time import perf_counter_ns
from typing import Literal, NoReturn, TYPE_CHECKING

from ._route_watch import _FlatRouteWatch
from .block_data import _ordinary_dry_vegetation_2259
from .block_raycast import _UNIT_BOX, _float32
from .blocks import BlockUpdate, _ORDINARY_MINING_REACH, _RoofedWaterShore, _UNSTABLE_WATER_FOOTING, _WadingShore
from .client_clock import ClientClock, TICK_PERIOD_NS, _next_input_slot, _skip_expired_input_slots
from .compression import PacketConnection
from .entities import (
    Entities, EntityLifecycleEvent, EntityState, VehicleLinkChange, _PLAYER, _VILLAGER, _VILLAGER_CURSOR_SIZE,
    _player_flag, _reported_dimension, _upright_box,
)
from .entity_cursor import Box
from .expression import animation
from .stair_motion import (
    _DOOR_PANEL_THICKNESS, _GRASS_PATH_DROP, is_stair_ascent, stair_height, tread_direct, tread_fall_floors, tread_footing,
    traversal_footing, traversal_stance, traversal_sweep, tread_stance, tread_sweep,
)
from .navigation import (
    AllGoal, AnyGoal, BlockFaceGoal, Cell, EntityNearGoal, EntityVisibilityGoal, FootGoal, NavigationEvent, NavigationGoal,
    NavigationEdit, NavigationPassage, NavigationPlan, NavigationResult, NavigationRules, NearXZGoal, Point,
    _GoalState, _LADDER_APPROACH, _LADDER_STRIDE, _ParkourChain, _STANDING_HEAD_HEIGHT,
    _StandingGraph, _TerrainFrontier,
    _VisibilityBudgetExhausted, _VisibilityScanBudget, _WATER_SHORT_SPAN, _aim_point,
    _block_face_cells, _is_gap_jump, _is_lower_slab_lane, _is_stone_ledge_drop,
    _ladder_descent_geometry, _ladder_platform_geometry, _ladder_platform_jump,
    _parkour_lane, _placement_blocked, _require_goal, _resolve_goal, _runout, _tower_column, _water_crossing_span,
)
from .passages import (
    _PassageClickUnavailable, _PassageObservation, _PassageState, _PressurePassageObservation,
    _passage_hit, _read_passage,
)
from .player_state import PlayerState, movement_speed_attribute, swimming_metadata
from .simulation import (
    PlayerSimulationControls, PlayerSimulationState, _AIR_FRICTION, _CAPTURE_HEIGHT, _GROUND_ACCELERATION,
    _GROUND_FRICTION, _JUMP_GRAVITY, _JUMP_VERTICAL_DRAG,
    _JUMP_BOOST_PER_LEVEL, _JUMP_TAKEOFF_SPEED, _PLAYER_HALF_WIDTH, _POSE_TOLERANCE, _REST_SPEED,
    _OrdinaryEdge, _axial_drop_coast, _capture_pose, _capture_simulation_pose, _capture_terrain, _clip_ladder_step, _collision_pose,
    _feet_support, _horizontal_delta, _horizontal_velocity, _jump_step, _manual_acceleration, _ordinary_coast,
    _ordinary_launch_pose, _ordinary_step_edge,
    _simulate_dry_step, simulate_player_step,
)

if TYPE_CHECKING:
    from .blocks import Blocks, _NavigationTerrainReads


@dataclass(frozen=True, slots=True)
class _NavigationEditResources:
    can_dig: Callable[[Cell], bool] | None = None
    place_count: int = 0
    snapshot: object = None
    mine_denied: bool = False
    build_denied: bool = False
    placement_materials: tuple[tuple[str, int], ...] = ()

    def plan_inputs(self, *, ignore_permissions=False):
        dig = None if self.mine_denied and not ignore_permissions else self.can_dig
        if self.build_denied and not ignore_permissions:
            return dig, 0, ()
        return dig, self.place_count, self.placement_materials

    def rejection(self, edit: NavigationEdit) -> str | None:
        if edit.kind == "dig" and self.mine_denied:
            return "mine_permission"
        if edit.kind == "place" and self.build_denied:
            return "build_permission"
        return None


@dataclass(slots=True)
class _OpenedPassage:
    action: NavigationPassage
    observation: _PassageObservation
    original: _PassageState
    opened: _PassageState
    revision: int
    entered: bool = False
    passed: bool = False
    restoring: bool = False


@dataclass(slots=True)
class _NavigationMiningEvidence:
    release_unconfirmed: bool = False
    break_receipt: BlockUpdate | None = None

    def observed(self, receipt: BlockUpdate | None):
        self.release_unconfirmed = True
        self.break_receipt = receipt

    def outcome(self, result: NavigationResult) -> NavigationResult:
        if not self.release_unconfirmed:
            return result
        reason = result.reason
        if reason is None and result.status == "unknown":
            reason = "mining_release_unconfirmed"
        return replace(result, reason=reason, mining_release_unconfirmed=True,
                       break_receipt=self.break_receipt)

    def attach(self, error: BaseException) -> None:
        if self.release_unconfirmed:
            error.mining_release_unconfirmed = True
            if self.break_receipt is not None:
                error.break_receipt = self.break_receipt


_NO_EDIT_RESOURCES = _NavigationEditResources()
_EditResources = Callable[[NavigationRules, object | None], _NavigationEditResources]
_ValidateEdit = Callable[[object | None], bool]
_ApplyEdit = Callable[
    [NavigationEdit, Callable[[], bool], _ValidateEdit, _ValidateEdit, Callable[[], Awaitable[int]], float,
     Callable[[BlockUpdate | None], None]],
    Awaitable[Literal["confirmed", "unknown", "unreachable"] | tuple[Literal["rejected"], str]],
]


_DOOR_PANEL_INSET = _DOOR_PANEL_THICKNESS + _PLAYER_HALF_WIDTH
_SPRINT_FORWARD_THRESHOLD = 0.8
_SPRINT_RESET_TIMEOUT = 4 * TICK_PERIOD_NS / 1e9
# Protocol 2225, vanilla Survival on ordinary dry ice.
_ICE_RETENTION = 0.8918
_ICE_ACCELERATION = 0.02249064
_ICE_REST_SPEED = 0.001 * (1 - _ICE_RETENTION)
# The final correction after a stop carries the last friction step (observed
# 5-22 mm); a wider cap than _REST_SPEED settles that snap without accepting a
# walking delta.
_RELEASE_SETTLE_SPEED = 0.025
# A due timer and its waiter can need several turns before the next client tick.
_NAVIGATION_SEARCH_SLICE_NS = TICK_PERIOD_NS // 4
_PARKOUR_FLIGHT_LIMIT = 14
_PARKOUR_RUNUP_LIMIT = 8
_PARKOUR_BRAKES = (0., -.25, -.5, -.75, -1.)
_DROP_PICKUP_RADIUS = 1.2
_DROP_DIRECT_PROBE_RADIUS = NavigationRules().search_radius
_FLIGHT_HORIZONTAL_ACCELERATION = 0.049
_FLIGHT_AIR_DRAG = 0.91
_FLIGHT_IDLE_DAMPING = 0.375
_FLIGHT_VERTICAL_DRAG = 0.6
_FLIGHT_HORIZONTAL_BRAKE = 1 - _FLIGHT_AIR_DRAG * _FLIGHT_IDLE_DAMPING
_FLIGHT_VERTICAL_BRAKE = 1 - _FLIGHT_VERTICAL_DRAG * _FLIGHT_IDLE_DAMPING
_FLIGHT_TAKEOFF_CLEARANCE = 1.5
# A normal grounded jump can still be airborne ten frames after the second press.
_FLIGHT_TAKEOFF_OBSERVATION = 10
_FLIGHT_BRAKING_TICKS = 8
_FLIGHT_HOVER_DRIFT = 0.0005
# Half a second at rest, plus two ticks for delivery and server sampling.
_FLIGHT_HOVER_TICKS = 12
# A rapid release and re-press can toggle Creative flight on the server.
_FLIGHT_JUMP_RELEASE_TICKS = 10
_GAP_FORWARD_FRAMES = 12
_GAP_SETTLE_FRAMES = 6
_GAP_MIN_TICKS = _GAP_FORWARD_FRAMES + 3 + _GAP_SETTLE_FRAMES
_STONE_DROP_FORWARD_FRAMES = 9
_STONE_DROP_SETTLE_FRAMES = 6
_STONE_DROP_MIN_TICKS = _STONE_DROP_FORWARD_FRAMES + 6 + _STONE_DROP_SETTLE_FRAMES
_LOWER_SLAB_SETTLE_FRAMES = 6
# The calibrated walk used 35 moving frames, then three to receive the exit correction and one to stop.
_LOWER_SLAB_MIN_TICKS = 35 + 4 + _LOWER_SLAB_SETTLE_FRAMES
_LOWER_SLAB_NEUTRAL_LIMIT = 24
_LADDER_RELEASE_PROGRESS = 1.5
_LADDER_NEUTRAL_FRAMES = 24
_LADDER_SETTLE_FRAMES = 6
_LADDER_SETTLE_DISTANCE = 0.035
_LADDER_DESCENT_PHASE_FRAMES = {"align": 20, "approach": 59, "hold": 37, "exit": 24, "settle": 12}
_LADDER_DESCENT_HOLD_FRAMES = 24
_WATER_PHASE_TICKS = {
    "enter": 36, "submerge": 15, "stand": 1, "prime": 1, "start": 12,
    "wall": 34, "step_lift": 38, "rise": 38, "brake": 20, "settle": 12,
}
_WATER_MIN_TICKS = 157
_WATER_MIN_AIR = _WATER_MIN_TICKS + 30
_ACTOR_FLAGS = 0
_ACTOR_FLAGS_EXTENDED = 92

_Control = Literal["forward", "back", "left", "right", "sprint", "sneak", "jump"]
_DIRECTION_CONTROLS = frozenset({"forward", "back", "left", "right"})
_CONTROLS = _DIRECTION_CONTROLS | {"sprint", "sneak", "jump"}

@dataclass(slots=True)
class _ManualControlUpdate:
    held: set[_Control]
    vector: tuple[float, float] | None
    sneaking: bool
    sprint_key: bool
    release_sprint: bool


_Landing = tuple[int, float, frozenset[tuple[int, int]]]
_PlayerCorrection = tuple[int, bool, tuple[float, float, float], tuple[float, float, float]]


@dataclass(frozen=True, slots=True)
class _OrdinaryAscentLanding:
    cell: Cell
    ground_tick: int
    # Optional correction identity for the existing post-search continuation.
    replan_grounding: _PlayerCorrection | None


def _block_column(x: float, z: float) -> tuple[int, int]:
    return math.floor(x), math.floor(z)


def _parkour_top_support(blocks: "Blocks", platform: Cell, x: float, z: float) -> bool | None:
    """Require a positive overlap with the platform's dry full-block top."""
    px, py, pz = platform
    width = _PLAYER_HALF_WIDTH
    if not (px - width < x < px + 1 + width and pz - width < z < pz + 1 + width):
        return False
    return blocks._parkour_support((px, py - 1, pz))


def _parkour_touchdown(
    blocks: "Blocks", platform: Cell, start: Point, proposal: Point,
) -> Point | Literal[False] | None:
    """Clip a descending feet sweep at a verified top, keeping its horizontal endpoint."""
    x, y, z = start
    nx, ny, nz = proposal
    level = platform[1]
    if not ny <= level < y:
        return False
    fraction = (y - level) / (y - ny)
    contact = (x + fraction * (nx - x), float(level), z + fraction * (nz - z))
    end = nx, float(level), nz
    support = (
        _parkour_top_support(blocks, platform, contact[0], contact[2]),
        _parkour_top_support(blocks, platform, nx, nz),
    )
    if False in support:
        return False
    checks = (*support,
        blocks._flight_clearance(start, contact),
        blocks._flight_clearance(contact, end),
    )
    if False in checks:
        return False
    return end if all(checks) else None


def _parkour_goal_stop(blocks: "Blocks", goal: Cell, feet: Point, velocity: Point) -> bool | None:
    """Check one possible settled pose against the exact goal cell."""
    x, y, z = feet
    if (_block_column(x, z) != (goal[0], goal[2]) or abs(y - goal[1]) > .001
            or max(map(abs, velocity)) >= _REST_SPEED):
        return False
    support = _parkour_top_support(blocks, goal, x, z)
    if support is not True:
        return support
    return blocks._flight_clearance(feet, feet)


def _parkour_predict_contact(blocks, start: Point, velocity: Point, yaw: float, landing: Cell,
                             drive_frames: int, launch_speed: float) -> tuple[Point, Point] | None:
    position = start
    vx, _, vz = velocity
    rise = _JUMP_TAKEOFF_SPEED
    flight = [start]
    for frame in range(_PARKOUR_FLIGHT_LIMIT):
        grounded = frame == 0
        acceleration = _manual_acceleration(launch_speed, grounded, True) if frame < drive_frames else 0.
        if grounded:
            acceleration += .2
        dx, dz = _horizontal_delta(0., 1., yaw, acceleration, 1.)
        dx, dz = dx + vx, dz + vz
        x, y, z = position
        proposal = (x + dx, y + rise, z + dz)
        vx, vz = _horizontal_velocity(dx, dz, grounded)
        if proposal[1] <= landing[1]:
            contact = _parkour_touchdown(blocks, landing, position, proposal)
            if contact is False or contact is None:
                return None
            if any(blocks._flight_clearance(a, b) is not True for a, b in pairwise(flight)):
                return None
            return contact, (vx, 0., vz)
        flight.append(proposal)
        position = proposal
        _, rise = _jump_step(y, float(landing[1]), rise)
    return None


def _parkour_predict_stop(blocks, landing: Cell, position: Point, velocity: Point,
                          yaw: float, speed: float, brake: float = 0.) -> Point | None:
    vx, _, vz = velocity
    ax, az = _horizontal_delta(0., brake, yaw, _manual_acceleration(speed, True, False), 1.)
    vx, vz = vx + ax, vz + az
    while vx or vz:
        x, y, z = position
        next_position = (x + vx, y, z + vz)
        if (_parkour_top_support(blocks, landing, next_position[0], next_position[2]) is not True
                or blocks._flight_clearance(position, next_position) is not True):
            return None
        position = next_position
        vx, vz = _horizontal_velocity(vx, vz, True)
    return position if _parkour_goal_stop(blocks, landing, position, (vx, 0., vz)) is True else None


def _parkour_predict_jump(blocks, start: Point, velocity: Point, yaw: float,
                          landing: Cell, drive_frames: int, launch_speed: float) -> Point | None:
    contact = _parkour_predict_contact(blocks, start, velocity, yaw, landing, drive_frames, launch_speed)
    if contact is None:
        return None
    return _parkour_predict_stop(blocks, landing, *contact, yaw, launch_speed)


def _parkour_chain_finish(
    blocks, middle: Cell, landing: Cell, launches: tuple[tuple[Point, Point], ...], nominal: Point,
    *, drive_frames: int = 1, require_supported_footprint: bool = False, yaw: float | None = None,
) -> tuple[float, float] | None:
    """Choose a common heading and grounded brake across verified second-launch branches."""
    if not launches:
        return None
    if yaw is None:
        yaw = math.atan2(nominal[0] - landing[0] - .5, landing[2] + .5 - nominal[2])
    contacts = []
    for position, velocity in launches:
        if (abs(position[1] - middle[1]) > .001
                or _parkour_top_support(blocks, middle, position[0], position[2]) is not True):
            return None
        for speed in (.10, .13):
            for drive in (drive_frames, drive_frames + 1):
                contact = _parkour_predict_contact(blocks, position, velocity, yaw, landing, drive, speed)
                if contact is None:
                    return None
                contacts.append(contact)
    for brake in _PARKOUR_BRAKES:
        if all((stop := _parkour_predict_stop(blocks, landing, *contact, yaw, speed, brake)) is not None
               and (not require_supported_footprint or _parkour_supported_footprint(blocks, landing, stop))
               for contact in contacts for speed in (.10, .13)):
            return yaw, brake
    return None


def _parkour_supported_footprint(blocks, landing, point):
    return all(blocks._parkour_support(cell) is True for cell in
               _walking_footprint(landing[1] - 1, point[0], point[2]))


def _parkour_launch_yaws(point, pad):
    x, _, z = point
    px, _, pz = pad
    yield math.atan2(x - px - .5, pz + .5 - z)
    # Try alternate headings within the observed top; the motion proof checks the actual footprint.
    for u, v in ((.1, .1), (.1, .9), (.9, .1), (.9, .9)):
        yield math.atan2(x - px - u, pz + v - z)


def _parkour_second_launch(blocks, middle, landing, point, velocity, drive_limit, *, full_support):
    headings = _parkour_launch_yaws(point, landing) if drive_limit > 2 else (None,)
    for yaw in headings:
        for drive in range(1, drive_limit + 1):
            finish = _parkour_chain_finish(blocks, middle, landing, ((point, velocity),), point,
                                           drive_frames=drive, require_supported_footprint=full_support, yaw=yaw)
            if finish is not None:
                return finish[0], drive
    return None


@dataclass(frozen=True, slots=True)
class _ParkourChainPose:
    feet: Point
    velocity: Point
    platform: Cell | None = None
    launch_tick: int | None = None
    rise: float = 0.


@dataclass(frozen=True, slots=True)
class _ParkourChainInput:
    yaw: float
    direction: float
    speed: float
    launch_to: Cell | None = None

    def advance(self, blocks, runway, level, tick: int, pose: _ParkourChainPose) -> _ParkourChainPose | None:
        """Predict the checked ordinary move-vector frame, including a swept top contact."""
        platform = pose.platform
        launch_tick, rise = pose.launch_tick, pose.rise
        grounded = launch_tick is None
        start = pose.feet
        supports = runway if platform is None else (platform,)

        def supported(point):
            return any(_parkour_top_support(blocks, cell, point[0], point[2]) is True for cell in supports)

        sprinting = self.direction >= _SPRINT_FORWARD_THRESHOLD
        acceleration = _manual_acceleration(self.speed, grounded, sprinting)
        dx, dz = _horizontal_delta(0., self.direction, self.yaw, acceleration, 1.)
        if self.launch_to is not None:
            if not grounded or not sprinting or not supported(start):
                return None
            platform, launch_tick, rise = self.launch_to, tick, _JUMP_TAKEOFF_SPEED
            boost_x, boost_z = _horizontal_delta(0., 1., self.yaw, .2, 1.)
            dx, dz = dx + boost_x, dz + boost_z
        dx, dz = dx + pose.velocity[0], dz + pose.velocity[2]
        x, y, z = start
        end = (x + dx, y + rise, z + dz)
        if launch_tick is not None:
            assert platform is not None
            if end[1] <= platform[1]:
                contact = _parkour_touchdown(blocks, platform, start, end)
                if contact is False or contact is None:
                    return None
                end = (contact[0], level, contact[2])
                launch_tick, rise = None, 0.
            else:
                if blocks._flight_clearance(start, end) is not True:
                    return None
                _, rise = _jump_step(y, level, rise)
        elif not _parkour_ground_sweep(blocks, supports, start, end):
            return None
        vx, vz = _horizontal_velocity(dx, dz, grounded)
        return _ParkourChainPose(end, (vx, end[1] - y, vz), platform, launch_tick, rise)


def _parkour_first_contacts(blocks, pose, yaw, middle):
    contacts = tuple(_parkour_predict_contact(
        blocks, pose.feet, pose.velocity, yaw, middle, _PARKOUR_FLIGHT_LIMIT, speed,
    ) for speed in (.10, .13))
    return () if None in contacts else contacts


def _parkour_ground_sweep(blocks, supports, start, end):
    """Require positive top overlap throughout the movement, including coasting."""
    if blocks._flight_clearance(start, end) is not True:
        return False
    intervals = []
    for cell in supports:
        lower, upper = -math.inf, math.inf
        for axis in (0, 2):
            side = cell[axis] - _PLAYER_HALF_WIDTH
            far = cell[axis] + 1 + _PLAYER_HALF_WIDTH
            distance = end[axis] - start[axis]
            if distance:
                first, last = sorted(((side - start[axis]) / distance, (far - start[axis]) / distance))
                lower, upper = max(lower, first), min(upper, last)
            elif not side < start[axis] < far:
                break
        else:
            if (lower < upper and lower < 1 and upper > 0
                    and blocks._parkour_support((cell[0], cell[1] - 1, cell[2])) is True):
                intervals.append((lower, upper))
    covered = 0.
    for lower, upper in sorted(intervals):
        if lower >= covered:
            return False
        covered = max(covered, upper)
        if covered > 1:
            return True
    return False


def _parkour_runway_coast(blocks, runway, pose):
    x, y, z = pose.feet
    vx, _, vz = pose.velocity
    stop = (x + vx / (1 - _GROUND_FRICTION), y, z + vz / (1 - _GROUND_FRICTION))
    return _parkour_ground_sweep(blocks, runway, pose.feet, stop)


class _ParkourPlanningTerrain:
    """Memoized facts for a synchronous proof against one observed terrain revision."""

    def __init__(self, blocks):
        self._parkour_support = lru_cache(maxsize=4096)(blocks._parkour_support)
        self._flight_clearance = lru_cache(maxsize=8192)(blocks._flight_clearance)

        @lru_cache(maxsize=4096)
        def floor_is_air(cell):
            return all(blocks._stance_air(blocks.observed_block(cell, layer=layer)) is True for layer in (0, 1))

        @lru_cache(maxsize=4096)
        def has_gap(first, last):
            fx, y, fz = first[0] + .5, first[1], first[2] + .5
            dx, dz = last[0] - first[0], last[2] - first[2]
            samples = 4 * max(abs(dx), abs(dz))
            for index in range(1, samples):
                x, z = fx + dx * index / samples, fz + dz * index / samples
                # An overlapping edge may support the foot while its center passes over air.
                if floor_is_air((math.floor(x), y - 1, math.floor(z))):
                    return True
            return False

        self.has_gap = has_gap


def _parkour_candidate_search(blocks):
    revision = terrain = None

    def generate(view, source, in_bounds, expired, adaptive, destination):
        nonlocal revision, terrain
        if view is not blocks:
            return _parkour_chain_candidates(view, source, in_bounds, expired, adaptive, destination)
        current = blocks.dimension_id, blocks._navigation_revision
        if revision != current:
            revision, terrain = current, _ParkourPlanningTerrain(blocks)
        return _parkour_chain_candidates(terrain, source, in_bounds, expired, adaptive, destination)

    return generate


def _parkour_chain_candidates(blocks, source, in_bounds, expired=None, adaptive=True, destination=None):
    """Prove a level two-jump edge from observed supports and a stock input model."""
    if not isinstance(blocks, _ParkourPlanningTerrain):
        blocks = _ParkourPlanningTerrain(blocks)
    sx, y, sz = source
    if blocks._parkour_support((sx, y - 1, sz)) is not True:
        return {}

    def center(cell):
        return cell[0] + .5, float(y), cell[2] + .5

    def clear_pad(cell):
        x, _, z = cell
        return (in_bounds(cell) and blocks._parkour_support((x, y - 1, z)) is True
                and blocks._flight_clearance(center(cell), center(cell)) is True)

    if destination is not None and (destination[1] != y or not clear_pad(destination)):
        return {}

    # The maximum sprint stride bounds both runway and launch carry. The air
    # acceleration and drag bound the subsequent stride regardless of heading.
    ground_stride = _manual_acceleration(.13, True, True) / (1 - _GROUND_FRICTION)
    runway_length = _PARKOUR_RUNUP_LIMIT * ground_stride
    air_stride = max(ground_stride + .2, _manual_acceleration(.13, False, True) / (1 - _AIR_FRICTION))
    first_reach = runway_length + _PARKOUR_FLIGHT_LIMIT * air_stride + 1.15
    second_reach = _PARKOUR_FLIGHT_LIMIT * (air_stride + .2) + 1.15
    radius = math.ceil(first_reach if destination is not None else first_reach + second_reach)
    pads = tuple((x, y, z) for x in range(sx - radius, sx + radius + 1)
                 for z in range(sz - radius, sz + radius + 1) if clear_pad((x, y, z)))
    runway = tuple(cell for cell in pads if math.hypot(cell[0] - sx, cell[2] - sz) <= runway_length + 1.15)
    landings = pads if destination is None else (destination,)

    def launch_profiles(middle, yaw):
        # Sprint speed observations can arrive after either of the first two inputs.
        profiles = []
        for walk_frames in (1, 2):
            pose = _ParkourChainPose(center(source), (0., 0., 0.))
            launches = []
            for tick in range(_PARKOUR_RUNUP_LIMIT):
                outside_source = _block_column(pose.feet[0], pose.feet[2]) != (sx, sz)
                if (tick >= walk_frames and (adaptive or outside_source)
                        and (contacts := _parkour_first_contacts(blocks, pose, yaw, middle))):
                    launches.append((outside_source, contacts))
                speed = .10 if tick < walk_frames else .13
                pose = _ParkourChainInput(yaw, 1., speed).advance(blocks, runway, y, tick, pose)
                if pose is None or not _parkour_runway_coast(blocks, runway, pose):
                    break
            profiles.append(launches)
        return profiles

    found = {}
    for middle in pads:
        if expired is not None and expired():
            return {}
        mx, _, mz = middle
        if not 1 < math.hypot(mx - sx, mz - sz) <= first_reach or not blocks.has_gap(source, middle):
            continue
        destinations = tuple(
            landing for landing in landings if abs(landing[0] - sx) + abs(landing[2] - sz) > 1
            and 1 < math.hypot(landing[0] - mx, landing[2] - mz) <= second_reach and blocks.has_gap(middle, landing)
        )
        for heading, yaw in enumerate(_parkour_launch_yaws(center(source), middle)):
            if heading and not adaptive:
                break
            possible = [landing for landing in destinations if landing not in found
                        or (heading == 0 and found[landing].second_drive_limit > 1)]
            if not possible:
                break
            profiles = launch_profiles(middle, yaw)
            if not all(profiles):
                continue
            for landing in possible:
                if expired is not None and expired():
                    return {}
                limits = [] if heading else [1]
                if adaptive and landing not in found:
                    limits.append(_PARKOUR_FLIGHT_LIMIT)
                for limit in limits:
                    if all(any((outside_source or limit > 1)
                               and all(_parkour_second_launch(blocks, middle, landing, *contact, limit,
                                                              full_support=limit > 1) is not None for contact in contacts)
                               for outside_source, contacts in launches) for launches in profiles):
                        found[landing] = _ParkourChain(runway, middle, landing, limit, yaw if heading else None)
                        break
    return found


def _ground_release_confirmed(grounding: _PlayerCorrection, release_tick: int) -> bool:
    tick, on_ground, _, (vx, _, vz) = grounding
    return tick >= release_tick and on_ground and abs(vx) < _REST_SPEED and abs(vz) < _REST_SPEED


def _matches_landing(landing: _Landing, tick: int, pos) -> bool:
    submitted_tick, feet_y, columns = landing
    return (tick >= submitted_tick and abs(float(pos.y) - (feet_y + 1.62)) <= 0.05
            and _block_column(pos.x, pos.z) in columns)


def _finite_rotation(pitch: float, yaw: float) -> tuple[float, float]:
    pitch, yaw = float(pitch), float(yaw)
    if not math.isfinite(pitch) or not math.isfinite(yaw):
        raise ValueError("pitch and yaw must be finite")
    return pitch, yaw


def _look_steps(max_step: tuple[float, float] | None) -> tuple[float, float] | None:
    if max_step is None:
        return None
    try:
        if isinstance(max_step, (str, bytes)):
            raise ValueError
        pitch, yaw = map(float, max_step)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("max_step must contain two positive finite steps") from error
    if not (math.isfinite(pitch) and math.isfinite(yaw) and pitch > 0 and yaw > 0):
        raise ValueError("max_step must contain two positive finite steps")
    return pitch, yaw


def _wire_angle(angle: float) -> float:
    try:
        rounded, = unpack("<f", pack("<f", angle))
    except OverflowError as error:
        raise ValueError("rotation exceeds the protocol angle range") from error
    if not math.isfinite(rounded):
        raise ValueError("rotation exceeds the protocol angle range")
    return rounded


def _wrap_yaw(angle: float) -> float:
    wrapped = math.remainder(angle, 360.0)
    return -180.0 if wrapped == 180.0 else wrapped


def _adjacent_wire_angle(angle: float, direction: float) -> float:
    if angle == 0:
        bits = 1 if direction > 0 else 0x80000001
    else:
        bits, = unpack("<I", pack("<f", angle))
        bits += 1 if (angle > 0) == (direction > 0) else -1
    result, = unpack("<f", pack("<I", bits))
    return result


def _step_wire_angle(start: float, target: float, limit: float, *, axis: Literal["pitch", "yaw"]) -> float:
    current, end = _wire_angle(start), _wire_angle(target)
    wrap = axis == "yaw"
    if wrap:
        current = _wrap_yaw(current)
    delta = _wrap_yaw(_wrap_yaw(end) - current) if wrap else end - current
    if abs(delta) <= limit:
        return target

    direction = math.copysign(1.0, delta)
    bound = current + direction * limit
    rounded = _wire_angle(_wrap_yaw(bound) if wrap else bound)
    candidate = _wrap_yaw(rounded) if wrap else rounded
    advance = _wrap_yaw(candidate - current) if wrap else candidate - current
    if abs(advance) > limit:
        # Nearest float32 rounded past the cap. Use its neighbor toward the start.
        candidate = _adjacent_wire_angle(candidate, -direction)
        if wrap:
            candidate = _wrap_yaw(candidate)
        advance = _wrap_yaw(candidate - current) if wrap else candidate - current
    if not 0 < direction * advance <= limit:
        raise ValueError(f"max_step cannot advance {axis} at protocol precision")
    return candidate


@dataclass(frozen=True, slots=True)
class _LookSubmission:
    waiter: asyncio.Future[int | None]
    target: tuple[float, float]
    max_step: tuple[float, float] | None

    def step(self, rotation: tuple[float, float]) -> tuple[float, float]:
        if self.max_step is None:
            return self.target
        pitch, yaw = rotation
        target_pitch, target_yaw = self.target
        pitch_step, yaw_step = self.max_step
        return (_step_wire_angle(pitch, target_pitch, pitch_step, axis="pitch"),
                _step_wire_angle(yaw, target_yaw, yaw_step, axis="yaw"))


def _prediction_terrain_known(blocks: "Blocks", position: tuple[float, float, float]) -> bool:
    if not all(map(math.isfinite, position)):
        return False
    x, y, z = position
    # Use the ordinary input's standing volume and the block just below its feet.
    feet = y - 1.62
    return all(
        blocks._stance_air(blocks.observed_block((i, j, k), layer=layer)) is not None
        for i in range(math.floor(x - _PLAYER_HALF_WIDTH), math.ceil(x + _PLAYER_HALF_WIDTH))
        for k in range(math.floor(z - _PLAYER_HALF_WIDTH), math.ceil(z + _PLAYER_HALF_WIDTH))
        for j in range(math.floor(feet + 0.001) - 1, math.ceil(feet + 1.8))
        for layer in (0, 1)
    )


@dataclass(frozen=True, slots=True)
class PredictionStep:
    """One submitted and fully committed ordinary local movement prediction."""

    input_tick: int
    position: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class BlockApproach:
    """Outcome based on observed terrain and the latest predicted stance.

    The frame count records submitted moving input. The feet block and Bedrock face are
    present on arrival. Server position and interaction acceptance are separate
    observations.
    """

    status: Literal["reached", "unobserved", "unreachable", "stopped", "budget_exhausted"]
    frames: int
    stand_position: tuple[int, int, int] | None = None
    face: int | None = None


_FlightStatus = Literal["predicted_arrived", "blocked", "unknown", "budget", "stopped"]


@dataclass(frozen=True, slots=True)
class FlightResult:
    """Local flight prediction at return, with the number of submitted input frames."""

    status: _FlightStatus
    frames: int
    feet_position: tuple[float, float, float] | None


@dataclass(frozen=True, slots=True)
class _FlightInput:
    vector: tuple[float, float] = (0.0, 0.0)
    vertical: int = 0
    yaw: float = 0.0

    def step(self, velocity):
        # BDS creative flight has no gravity. An idle axis damps differently
        # from a held direction. The packet still carries the actual keys.
        strafe, forward = self.vector
        vx, vy, vz = velocity
        if strafe or forward:
            sine, cosine = math.sin(self.yaw), math.cos(self.yaw)
            vx += _FLIGHT_HORIZONTAL_ACCELERATION * (strafe * cosine - forward * sine)
            vz += _FLIGHT_HORIZONTAL_ACCELERATION * (forward * cosine + strafe * sine)
            horizontal_drag = _FLIGHT_AIR_DRAG
        else:
            horizontal_drag = _FLIGHT_AIR_DRAG * _FLIGHT_IDLE_DAMPING
        if self.vertical:
            vy += 0.15 if self.vertical > 0 else -0.22
        elif not (strafe or forward):
            vy *= _FLIGHT_IDLE_DAMPING
        return (vx, vy, vz), (vx * horizontal_drag, vy * _FLIGHT_VERTICAL_DRAG, vz * horizontal_drag)


class _FlightInterrupted(Exception):
    pass


class _LowerSlabDeparture(Exception):
    pass


class _StraightWalkUnsafe(Exception):
    pass


class _IdleFallStale(Exception):
    """A checked idle frame ceased to be current before transport submission."""


class _PassagePlayerBlocked(_StraightWalkUnsafe):
    pass


class _PassageRunoutBlocked(_PassagePlayerBlocked):
    def __init__(self, delta):
        self.delta = delta


class _WalkInterrupted(Exception):
    def __init__(self, result):
        self.result = result


@dataclass(frozen=True, slots=True)
class ForwardInput:
    """Facing in degrees and forward distance in blocks for one flat-ground frame."""

    yaw: float
    distance: float

    def __post_init__(self):
        if not math.isfinite(self.yaw) or not math.isfinite(self.distance) or self.distance < 0:
            raise ValueError("forward input requires a finite yaw and a finite nonnegative distance")


def _dry_cruise_floor(blocks, floor):
    return blocks._dry_full_support(floor, ordinary_friction=True) is True


def _dry_cruise_stance(blocks, cell):
    x, y, z = cell
    feet = blocks.observed_block(cell)
    cover = None if feet is None else blocks._vanilla_state(feet.runtime_id)
    return (_dry_cruise_floor(blocks, (x, y - 1, z))
            and blocks._flat_stance(cell, allow_vegetation=(
                _ordinary_dry_vegetation_2259(cover) if blocks._protocol == 2259 else
                cover is not None and cover.name in ("minecraft:fern", "minecraft:short_grass"))) is True)


def _abandon_navigation(invalidate, outcome, status, reason):
    """Discard the unusable route and preserve why execution stopped."""
    invalidate(reason)
    return outcome(status, reason=reason)


def _fresh_walk_correction(observation, position, plan_sequence, seen_cells, cell, *, remaining, expired, stopped):
    """A current accepted own correction may invalidate one ordinary walk plan."""
    return (remaining > 0 and not (expired or stopped)
            and observation is not None
            and observation.source == "CorrectPlayerMovePrediction"
            and observation.sequence > plan_sequence
            and observation.position is position
            and cell not in seen_cells)


def _recent_dry_approach(blocks, source, step, plan, pose, position) -> bool:
    """Validate the latest committed level step, not the original stance."""
    if step is None or pose is None:
        return False
    walked_plan, stamp, before, after = step
    if walked_plan is not plan or stamp != pose or after is not position or before[1] != after[1]:
        return False
    x, y, z = before
    nx, _, nz = after
    if not all(_dry_cruise_stance(blocks, cell)
               for cell in _walking_sweep(source[1], x, z, nx - x, nz - z)):
        return False
    feet_y = y - 1.62
    return blocks._level_walk_clearance((x, feet_y, z), (nx, feet_y, nz)) is True


def _dry_ice_stance(blocks, cell):
    x, y, z = cell
    return (blocks._dry_full_support((x, y - 1, z), ("minecraft:ice",)) is True
            and blocks._flat_stance(cell) is True)


def _walking_sweep(y: int, x: float, z: float, dx: float, dz: float) -> Iterator[Cell]:
    columns = range(math.floor(min(x, x + dx) - _PLAYER_HALF_WIDTH),
                    math.floor(max(x, x + dx) + _PLAYER_HALF_WIDTH) + 1)
    rows = range(math.floor(min(z, z + dz) - _PLAYER_HALF_WIDTH),
                 math.floor(max(z, z + dz) + _PLAYER_HALF_WIDTH) + 1)
    return ((a, y, b) for a in columns for b in rows)


def _walking_footprint(y: int, x: float, z: float) -> set[Cell]:
    return set(_walking_sweep(y, x, z, 0.0, 0.0))


def _walking_segment_cells(y: int, x: float, z: float, dx: float, dz: float) -> Iterator[Cell]:
    def interval(column, start, delta):
        low, high = column - _PLAYER_HALF_WIDTH, column + 1 + _PLAYER_HALF_WIDTH
        if delta == 0:
            return (0.0, 1.0) if low < start < high else (1.0, 0.0)
        a, b = (low - start) / delta, (high - start) / delta
        return max(0.0, min(a, b)), min(1.0, max(a, b))

    # A column is swept only while both axes overlap it at the same time.
    x_end = x + dx
    for column in range(math.floor(min(x, x_end) - _PLAYER_HALF_WIDTH),
                        math.ceil(max(x, x_end) + _PLAYER_HALF_WIDTH)):
        enter, leave = interval(column, x, dx)
        if enter >= leave:
            continue
        a, b = z + dz * enter, z + dz * leave
        # Limit the candidate rows to this column's swept band. Include one
        # extra row at each end for rounding before the exact interval test.
        row_min = math.floor(min(a, b) - _PLAYER_HALF_WIDTH) - 1
        row_max = math.ceil(max(a, b) + _PLAYER_HALF_WIDTH) + 1
        for row in range(row_min, row_max):
            row_enter, row_leave = interval(row, z, dz)
            if max(enter, row_enter) < min(leave, row_leave):
                yield column, y, row


def _direct_window_exit(window: _StandingGraph, level: int, start, end):
    """Locate the first cardinal center crossing of this window's outer boundary."""
    crossings = []
    for axis, origin in enumerate(window.origin[::2]):
        low, high = origin - window.rules.search_radius, origin + window.rules.search_radius + 1
        if low <= end[axis] < high:
            continue
        direction = 1 if end[axis] >= high else -1
        edge = high if direction > 0 else low
        delta = end[axis] - start[axis]
        if not delta:
            return None
        crossing = (edge - start[axis]) / delta
        crossings.append((crossing, axis, edge, direction))
    if not crossings:
        return None
    fraction, axis, edge, direction = min(crossings)
    if not 0 <= fraction <= 1:
        return None
    across = 1 - axis
    side = start[across] + (end[across] - start[across]) * fraction
    if end[across] != start[across] and abs(side - round(side)) <= 1e-9:
        # A simultaneous turn at the outer corner has no ordered cardinal crossing.
        return None
    point = (edge, side) if axis == 0 else (side, edge)
    inner = edge - 1 if direction > 0 else edge
    row = math.floor(side)
    stance = (inner, level, row) if axis == 0 else (row, level, inner)
    exit_cell = ((inner + direction, level, row) if axis == 0 else (row, level, inner + direction))
    if not window.in_bounds(stance):
        return None
    return stance, exit_cell, point


@dataclass(frozen=True, slots=True)
class _DirectWindowHandoff:
    stance: Cell
    next_cell: Cell
    plan: NavigationPlan


@dataclass(frozen=True, slots=True)
class MovementState:
    """Predicted feet position and velocity in blocks per client tick.

    Ground describes server observations, with an unknown state after an
    ungrounded teleport until the next travel observation. Corrections count
    every received local-player correction. Moving also covers a ground release
    whose remaining motion cannot be predicted until the server reports a stop.
    Sprint and sneak describe submitted inputs. Glide and crawl reflect
    local-player metadata, with None until observed. Predicted support contact
    is local evidence only and never changes ground.
    """

    feet_position: tuple[float, float, float] | None
    velocity: tuple[float, float, float]
    on_ground: bool | None
    correction_count: int
    moving: bool
    sprint_key_down: bool
    sprinting: bool
    sneaking: bool
    gliding: bool | None = None
    crawling: bool | None = None
    predicted_support_contact: bool | None = None


@dataclass(slots=True)
class _PoseIntent:
    enabled: bool
    awaiting_opposite: bool
    confirmed: bool = False

    def observe(self, value: bool | None) -> None:
        if not self.confirmed:
            if value is not self.enabled:
                self.awaiting_opposite = False
            elif not self.awaiting_opposite:
                self.confirmed = True


@dataclass(slots=True)
class _BoatInput:
    entity_id: int
    runtime_id: int
    directions: tuple[float, float]
    correction_tick: int
    player_pose_anchor: EntityState | None = None


@dataclass(slots=True)
class _HorseInput:
    entity_id: int
    runtime_id: int
    directions: tuple[int, int]
    unsubscribe: tuple[Callable[[], None], ...]


class _FollowTargetLost(Exception):
    pass


class _NavigationGroundSpeedLost(Exception):
    pass


@dataclass(slots=True)
class _NavigationGroundSpeed:
    blocks: "Blocks"
    stance: tuple
    tick: int
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class _StandingNearState(_GoalState):
    clearance: Callable[[Point, Point], bool | None] = field(kw_only=True)

    def check(self, cell, *, eye=None, feet=None, **options):
        near, matches = _GoalState.check(self, cell, eye=eye, feet=feet, **options)
        if near is not True:
            return near, matches
        x, feet_y, z = cell
        if feet is None:
            feet = (x + 0.5, feet_y, z + 0.5) if eye is None else (eye[0], feet_y, eye[2])
        return self.clearance(feet, self.point), matches


class _FollowNearState(_GoalState):
    __slots__ = ()

    def check(self, cell, *, eye=None, feet=None, **options):
        if eye is not None:
            feet = eye[0], eye[1] - 1.62, eye[2]
        return super().check(cell, eye=eye, feet=feet, **options)


@dataclass(frozen=True, slots=True)
class PositionObservation:
    """One accepted server position report for the local player."""

    position: tuple[float, float, float]
    source: Literal["MovePlayer", "CorrectPlayerMovePrediction", "ServerPlayerPostMovePosition",
                    "ChangeDimension", "Respawn"]
    sequence: int


@dataclass(frozen=True, slots=True)
class PredictedLanding:
    """A locally predicted landing after its input frame was submitted."""

    jump_tick: int
    landing_tick: int
    feet_position: tuple[float, float, float]


@dataclass(slots=True)
class _PredictedJump:
    tick: int
    launch: tuple[float, float, float]
    swept_to: tuple[float, float, float]
    stop_watching: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class _IdleFallContact:
    blocks: "Blocks"
    dimension: int
    pose: tuple
    sequence: int
    grounding: _PlayerCorrection
    position: Point
    terrain: "_NavigationTerrainReads | None" = None


@dataclass(frozen=True, slots=True)
class _RespawnIdleFall:
    """A short dry gravity sequence anchored to an actual unreported Respawn."""
    blocks: "Blocks"
    observation: PositionObservation
    epoch: int
    pose: tuple
    prediction_pose: tuple
    terrain: "_NavigationTerrainReads"
    position: Point
    velocity: Point
    frames: tuple[PlayerSimulationState, ...]


@dataclass(frozen=True, slots=True)
class _IdleFallRelease:
    position: Point
    velocity: Point
    pose: tuple
    grounding: _PlayerCorrection
    floor: float
    columns: frozenset[tuple[int, int]]
    # None is a committed ordinary dry landing, rather than a tread runout.
    forward: tuple[int, int] | None
    grounded: bool = False
    revision: int | None = None


@dataclass(slots=True)
class _PredictedDescent:
    """A submitted ledge step and its simulation from an accepted correction."""

    landing: _Landing
    source_column: tuple[int, int]
    blocks: "Blocks"
    dimension: int
    pose: tuple
    correction: _PlayerCorrection | None = None
    position: Point | None = None
    fall_speed: float = 0.0

    @property
    def eye_y(self) -> float:
        return self.landing[1] + 1.62

    @property
    def landed(self) -> bool:
        return self.position is not None and self.position[1] == self.eye_y

    def supports(self, position: Point, *, dx: float = 0.0, dz: float = 0.0) -> bool:
        x, _, z = position
        if not all(map(math.isfinite, (*position, x + dx, z + dz))):
            return False
        level = int(self.landing[1])
        landed = self.landed
        for cell in _walking_sweep(level, x, z, dx, dz):
            x, y, z = cell
            if not landed and (x, z) not in self.landing[2]:
                return False
            floor = (x, y - 1, z)
            block = self.blocks.observed_block(floor)
            state = None if block is None else self.blocks._vanilla_state(block.runtime_id)
            if (state is None or not state.unit_cube or state.outline != _UNIT_BOX
                    or state.unsafe_support or state.unresolved_overhang
                    or self.blocks._stance_air(self.blocks.observed_block(floor, layer=1)) is not True):
                return False
            if landed:
                if self.blocks._flat_stance(cell, allow_vegetation=True) is not True:
                    return False
            elif self.blocks._descent_landing(cell, runout=True) is not True:
                return False
        return True


class Movement:
    def __init__(self, packets, player_id, *, input_source: Callable[[], ForwardInput] | None = None,
                 on_input_sent: Callable[[int, int], None] | None = None, clock: ClientClock | None = None,
                 prediction_enabled: bool = True, movement_speed: float | None = None,
                 entities: Entities | None = None, _dimensions=None,
                 _gap_jump_allowed: Callable[[], bool] | None = None,
                 _speed_effect_walk_allowed: Callable[[float], bool] | None = None,
                 _jump_boost_level: Callable[[], int | None] | None = None,
                 _ascent_jump_boost: Callable[[], int | None] | None = None,
                 _navigation_air_supply: Callable[[], int | None] | None = None,
                 _navigation_hunger: Callable[[], float | None] | None = None,
                 _prediction_flying: Callable[[], bool] | None = None,
                 _on_input_clock_failure: Callable[[Exception], None] | None = None):
        self.packets = packets
        self.player_id = int(player_id)
        self._clock = ClientClock() if clock is None else clock
        self._dimensions = _dimensions
        self._on_input_clock_failure = _on_input_clock_failure
        self._input_source = input_source
        self._input_owner = None
        self._owned_dry = None
        self._selected_input_earliest_ns = 0
        self._prediction_enabled = prediction_enabled
        self._on_input_sent = on_input_sent
        self._gap_jump_allowed = _gap_jump_allowed
        self._speed_effect_walk_allowed = _speed_effect_walk_allowed
        self._jump_boost_level = _jump_boost_level
        self._ascent_jump_boost = _ascent_jump_boost
        self._navigation_air_supply = _navigation_air_supply
        self._navigation_hunger = _navigation_hunger
        self._prediction_flying = _prediction_flying
        self._prediction_observers: dict[object, Callable[[PredictionStep], None]] = {}
        self.position: tuple[float, float, float] | None = None
        self._position_observation: PositionObservation | None = None
        self._position_sequence = 0
        self._external_motion_position_sequence: int | None = None
        self._input_position: tuple[float, float, float] | None = None
        self._input_origin_revision = 0
        self._ground_correction_tick: int | None = None
        self._server_grounding: _PlayerCorrection | None = None
        self._grounded_move_landing: PositionObservation | None = None
        self._jump_descent_correction: _PlayerCorrection | None = None
        self._observe_travel_position: Callable[[int | None, bool | None, tuple[float, float, float], float], None] | None = None
        self._observed_ground: bool | None = None
        self._fall_velocity: float | None = None
        self._idle_fall_contact: _IdleFallContact | None = None
        self._idle_fall_release: _IdleFallRelease | None = None
        self._respawn_idle_fall: _RespawnIdleFall | None = None
        self._respawn_fall_requests: set[Cell] = set()
        self._actor_flag_words: dict[int, int] = {}
        self._pose_intents: dict[int, _PoseIntent] = {}
        self._pending_glide_starts = 0
        self._pose_candidate: tuple[int, _PoseIntent] | None = None
        self._pose_generation = 0
        self._prediction_pose_revision = 0
        self._correction_count = 0
        self._last_correction_tick = -1
        self._unconfirmed_ground_release_tick: int | None = None
        self._unpredicted_release_tick: int | None = None
        self._predicted_ground_release: tuple[int, int] | None = None
        self._flight_start_tick: int | None = None
        self._velocity = (0.0, 0.0, 0.0)
        self._manual_vector: tuple[float, float] | None = None
        self._held_controls: set[_Control] = set()
        self._move_target: tuple[float, float, float] | None = None
        self._movement_speed = 0.1 if movement_speed is None else movement_speed
        self._movement_speed_reported = movement_speed is not None
        self._movement_speed_tick = 0
        self._observed_sprint_speed_at = None
        self._observed_walk_speed_at = None
        self._ground_speed_inputs = deque(maxlen=3)
        self._ground_stop_input = None
        self._ground_speed_moved_sequence = None
        self._teleport_speed_anchor = None
        self._teleport_speed_rest = None
        self._navigation_ground_speed: _NavigationGroundSpeed | None = None
        self._sprint_reset_walk_tick = None
        self._rotation = (0.0, 0.0)  # pitch, yaw in degrees
        self._last_submitted_rotation: tuple[float, float] | None = None
        self._sending_rotation: tuple[float, float] | None = None
        self._look_submission: _LookSubmission | None = None
        self._ray_pose_current = False
        self._observed_feet_ride_epoch: int | None = None
        self._tick = 1
        self._teleport_pending: int | None = None
        self._sneaking = False
        self._sneak_release_pending = False
        self._sprint_key = False
        self._sprinting = False
        self._sprint_release_pending = False
        self._swim_submitted: tuple[int, bool] | None = None
        self._swimming: bool | None = None
        self._swim_metadata_tick = 0
        self._swim_epoch = 0
        self._water_swim_tick: int | None = None
        self._jump_floor_y: float | None = None
        self._jump_start_tick: int | None = None
        self._jump_surface: Callable[[float, float], float | None] | None = None
        self._pending_landing: _Landing | None = None
        self._landing_candidate: _Landing | None = None
        self._predicted_descent: _PredictedDescent | None = None
        self._predicted_jump: _PredictedJump | None = None
        self._predicted_landing_observers: dict[object, Callable[[PredictedLanding], None]] = {}
        self._predicted_jump_blocks: Blocks | None = None
        self._dimension_epoch = 0
        self._jump_velocity = 0.0
        self._sprint_jump_extra = (0.0, 0.0)
        self._jump_was_pressed = False
        self._jump_release_clock_tick: int | None = None
        self._updated = asyncio.Event()
        self._unsubscribe = None
        self._action_lock = asyncio.Lock()
        self._stop_requested = False
        self._active_done: asyncio.Event | None = None
        self._navigation_pose: asyncio.Task | None = None
        self._parkour_control: asyncio.Timeout | None = None
        self._navigation_wake: asyncio.Event | None = None
        self._navigation_edit: asyncio.Task | None = None
        self._follow_target_id: int | None = None
        self._ticker: asyncio.Task | None = None
        self._closing = False
        self._server_disconnected = False
        self._server_disconnect_error = None
        self._entities = entities
        self._boat_input: _BoatInput | None = None
        self._unsubscribe_boat = None
        self._horse_input: _HorseInput | None = None
        self._awaiting_dismount_pose = False
        self._respawn_pending = False

    def _bind_player_input(self) -> None:
        self._input_owner = self.packets._claim_player_input()

    def start(self, *, _reader=None):
        if _reader is not None and _reader is not self.packets._reader_task:
            raise RuntimeError("movement requires its connection's play reader")
        self._unsubscribe = self.packets.subscribe_raw(self._on_packet)
        self._clock.start()
        reader = self.packets.start_receiving() if _reader is None else _reader
        if reader is not None:
            reader.add_done_callback(self._reader_ended)
        self._ticker = asyncio.create_task(self._run_inputs(reader))

    def _reader_ended(self, reader) -> None:
        self._prediction_observers.clear()
        self._clear_horse_input()
        self._clear_pose_observations()
        if reader.cancelled() and self._ticker is not None:
            self._ticker.cancel()
        if self._on_input_clock_failure is None:
            self._clock.stop()

    @property
    def _changing_dimension(self) -> bool:
        return self._dimensions is not None and self._dimensions.active is not None

    @property
    def _can_send_input(self) -> bool:
        return (self._input_position is not None and not self._closing
                and not self._changing_dimension and not self._respawn_pending
                and (self._owned_dry is None or self._owned_dry.allows_ordinary_input()))

    def _require_input(self) -> None:
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._owned_dry is not None and not self._owned_dry.allows_ordinary_input():
            raise PermissionError("owned navigation requires a current observed pose")
        if self._changing_dimension:
            raise RuntimeError("player input is unavailable during a dimension transition")
        if self._respawn_pending:
            raise ConnectionError("movement is waiting for the player to respawn")

    def _clear_pose_observations(self, *, keep_actor_flags: bool = False) -> None:
        self._fall_velocity = None
        self._predicted_descent = None
        self._grounded_move_landing = None
        self._jump_descent_correction = None
        if not keep_actor_flags:
            self._actor_flag_words.clear()
        self._pose_intents.clear()
        self._pose_candidate = None
        self._pose_generation += 1
        self._predicted_ground_release = None
        self._sneak_release_pending = False
        self._last_submitted_rotation = None
        self._sending_rotation = None

    def _finish_jump(self) -> None:
        self._jump_descent_correction = None
        self._discard_predicted_jump()
        self._jump_floor_y = None
        self._jump_start_tick = None
        self._jump_surface = None
        self._jump_velocity = 0.0

    def _clear_boat_input(self, change: VehicleLinkChange | None = None) -> None:
        controls, self._boat_input = self._boat_input, None
        if self._unsubscribe_boat is not None:
            self._unsubscribe_boat()
            self._unsubscribe_boat = None
        if controls is None:
            return
        anchor = controls.player_pose_anchor
        boat = self._entities.get(controls.runtime_id)
        # Vanilla can send the local PLAYER correction just before the NONE link.
        if (change is not None and change.reason == "link" and change.after is None
                and anchor is not None and boat is not None and boat.entity_id == controls.entity_id
                and (boat.position, boat.boat_rotation) == (anchor.position, anchor.boat_rotation)):
            return
        self.position = self._input_position = None
        self._position_observation = None
        self._updated.clear()
        self._ray_pose_current = False
        self._awaiting_dismount_pose = True
        self._last_correction_tick = max(self._last_correction_tick, controls.correction_tick - 1)
        self._server_grounding = None
        self._ground_correction_tick = None
        self._observed_ground = None
        self._velocity = (0.0, 0.0, 0.0)

    def _observed_driver_boat(self) -> EntityState | None:
        if self._entities is None:
            return None
        link = self._entities.vehicle()
        if link is None or link.role != "RIDING" or link.vehicle_runtime_id is None:
            return None
        state = self._entities.get(link.vehicle_runtime_id)
        if state is not None and state.entity_id == link.vehicle_entity_id and state.boat_rotation is not None:
            return state
        return None

    def _active_boat(self) -> EntityState | None:
        controls = self._boat_input
        if controls is None:
            return None
        boat = self._observed_driver_boat()
        if boat is None or (boat.entity_id, boat.runtime_id) != (controls.entity_id, controls.runtime_id):
            self._clear_boat_input()
            return None
        return boat

    def _observed_driver_horse(self) -> EntityState | None:
        if self._entities is None:
            return None
        link = self._entities.vehicle()
        if link is None or link.role != "RIDING" or link.vehicle_runtime_id is None:
            return None
        horse = self._entities.get(link.vehicle_runtime_id)
        if (horse is None or horse.entity_id != link.vehicle_entity_id
                or horse.actor_type not in ("minecraft:horse", "minecraft:donkey", "minecraft:mule")):
            return None
        metadata = self._entities.observed_entity_metadata(horse.runtime_id)
        flags = None if metadata is None else metadata.get(_ACTOR_FLAGS)
        if flags is None or flags.type_id != 7:  # The actor's low flag word is a wire int64.
            return None
        bits = flags.value
        b = self.packets.protocol.binding.ActorFlags
        required = (1 << b.TAMED) | (1 << b.SADDLED)
        if bits & required == required and not bits & (1 << b.BABY):
            return horse
        return None

    def _clear_horse_input(self, _change: VehicleLinkChange | None = None) -> None:
        controls, self._horse_input = self._horse_input, None
        if controls is not None:
            for stop in controls.unsubscribe:
                stop()

    def _horse_directions(self) -> tuple[int, int] | None:
        controls = self._horse_input
        if controls is None:
            return None
        horse = self._observed_driver_horse()
        if horse is None or (horse.entity_id, horse.runtime_id) != (controls.entity_id, controls.runtime_id):
            self._clear_horse_input()
            return None
        return controls.directions

    def _on_horse_lifecycle(self, event: EntityLifecycleEvent) -> None:
        controls = self._horse_input
        if (controls is not None and event.kind == "left"
                and (event.entity.entity_id, event.entity.runtime_id) == (controls.entity_id, controls.runtime_id)):
            self._clear_horse_input()

    def _require_ground_input(self) -> None:
        if self._owned_dry is not None:
            self._require_input()
        if self._entities is not None and self._entities.vehicle() is not None:
            raise RuntimeError("ground movement requires leaving the vehicle")
        if self._awaiting_dismount_pose:
            raise RuntimeError("player position is not synchronized after dismount")

    def _require_prediction(self) -> None:
        if not self._prediction_enabled:
            raise RuntimeError("movement prediction is disabled")

    @property
    def prediction_enabled(self) -> bool:
        return self._prediction_enabled

    def _require_prediction_toggle_stance(self, player_state: PlayerState) -> None:
        self._check_pose_control()
        self._require_input()
        self._require_ground_input()
        self._clock.get_tick()
        if (self._active_done is not None or self._move_target is not None or self._held_controls
                or self._pending_glide_starts or self._jump_was_pressed
                or self._sprint_key or self._sprinting or self._sneaking):
            raise RuntimeError("movement prediction cannot change while movement controls are active")
        flags = self.packets.protocol.binding.ActorFlags
        if (self._incompatible_pose() or self._gliding_or_crawling() or self._actor_flag(flags.SNEAKING)
                or self._swimming or (self._swim_submitted and self._swim_submitted[1])
                or player_state.abilities.flying or player_state.flight_target(require_permission=False)[0]):
            raise RuntimeError("movement prediction can only change in the standing pose")
        if (self._observed_ground is not True or self._teleport_pending is not None
                or self.observed_feet_position is None
                or self._stationary_mining_pose() is None or any(self._velocity)):
            raise RuntimeError("movement prediction requires a synchronized stationary player")

    async def set_prediction_enabled(self, enabled: bool, player_state: PlayerState) -> None:
        self._require_input()
        if enabled == self._prediction_enabled:
            return
        self._require_prediction_toggle_stance(player_state)
        async with self._action_lock:
            self._require_input()
            if enabled == self._prediction_enabled:
                return
            self._require_prediction_toggle_stance(player_state)
            self._clear_manual_input()
            self._finish_jump()
            self._pending_landing = None
            self._sprint_jump_extra = (0.0, 0.0)
            self._sprint_release_pending = False
            self._fall_velocity = None
            self._prediction_enabled = enabled

    def _actor_flag(self, flag: int) -> bool | None:
        index = _ACTOR_FLAGS if flag < 64 else _ACTOR_FLAGS_EXTENDED
        word = self._actor_flag_words.get(index)
        return None if word is None else bool(word & (1 << (flag % 64)))

    def _incompatible_pose(self) -> bool:
        b = self.packets.protocol.binding
        return any(self._actor_flag(flag) for flag in (b.ActorFlags.RIDING, b.ActorFlags.SWIMMING, b.ActorFlags.SLEEPING))

    def _gliding_or_crawling(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return any(self._actor_flag(flag) or (flag in self._pose_intents and self._pose_intents[flag].enabled)
                   for flag in (flags.GLIDING, flags.CRAWLING))

    def _standing_jump_pose(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return (self._prediction_enabled and self._teleport_pending is None and self.observed_feet_position is not None
                and not self._sneaking and not self._gliding_or_crawling()
                and all(self._actor_flag(flag) is False for flag in
                        (flags.RIDING, flags.SWIMMING, flags.SLEEPING, flags.GLIDING, flags.CRAWLING, flags.SNEAKING))
                and self._gap_jump_allowed is not None and self._gap_jump_allowed())

    def _subscribe_predicted_landings(self, callback: Callable[[PredictedLanding], None]) -> Callable[[], None]:
        token = object()
        observers = self._predicted_landing_observers
        observers[token] = callback

        def unsubscribe() -> None:
            observers.pop(token, None)
            if not observers:
                self._discard_predicted_jump()

        return unsubscribe

    def _discard_predicted_jump(self) -> None:
        jump, self._predicted_jump = self._predicted_jump, None
        if jump is not None and jump.stop_watching is not None:
            stop, jump.stop_watching = jump.stop_watching, None
            stop()

    def _end_predicted_landing_observation(self) -> None:
        self._discard_predicted_jump()
        self._predicted_landing_observers.clear()

    def _publish_predicted_landing(self, event: PredictedLanding) -> None:
        for callback in tuple(self._predicted_landing_observers.values()):
            try:
                callback(event)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "predicted landing observer failed", "exception": error, "callback": callback,
                })

    def _subscribe_prediction_steps(self, callback: Callable[[PredictionStep], None]) -> Callable[[], None]:
        return PacketConnection._subscribe_input_submission(self._prediction_observers, callback)

    def _invalidate_prediction_pose(self) -> None:
        # Remember a disqualifying pose even if it clears before send returns.
        self._prediction_pose_revision += 1
        self._predicted_ground_release = None
        self._grounded_move_landing = None
        self._jump_descent_correction = None
        self._discard_predicted_jump()
        self._predicted_descent = None
        self._idle_fall_contact = None
        self._idle_fall_release = None

    def _nonordinary_prediction_flags(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return any(self._actor_flag(flag) for flag in (flags.RIDING, flags.GLIDING, flags.SLEEPING))

    def _ordinary_prediction_pose(self):
        if not self._prediction_enabled:
            return None
        ride_epoch = self._entities._own_unmounted_epoch if self._entities is not None else 0
        if (not self._can_send_input or not self._ray_pose_current or ride_epoch is None
                or ride_epoch != self._observed_feet_ride_epoch
                or self._prediction_flying is not None and self._prediction_flying()):
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if self._nonordinary_prediction_flags():
            return None
        glide = self._pose_intents.get(flags.GLIDING)
        if glide is not None and glide.enabled:
            return None
        return (ride_epoch, self._prediction_pose_revision, self._actor_flag(flags.SNEAKING),
                self._actor_flag(flags.CRAWLING), self._swimming)

    @staticmethod
    def _dry_prediction_pose(pose):
        """Absent and clear swimming metadata are equivalent only for proved dry motion."""
        return (*pose[:-1], False) if pose is not None and pose[-1] is None else pose

    def _ground_speed_pose(self, *, airborne_stop=False):
        if self._server_disconnected or self._swimming or (self._observed_ground is False and not airborne_stop):
            return None
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            position_sequence = self._position_sequence if airborne_stop or self._observed_ground is not True else None
            return self._active_done, self._pose_generation, self._correction_count, (*pose, position_sequence)
        return None

    @staticmethod
    def _ground_speed_stance_matches(submitted, current) -> bool:
        if submitted == current:
            return True
        ride_epoch, revision, sneaking, crawling, swimming, position_sequence = submitted
        # The first clear crawl flag can confirm an already grounded, unsneaking walk.
        return (position_sequence is None and sneaking is False and crawling is None and swimming is False
                and current == (ride_epoch, revision, False, False, False, None))

    def _ground_speed_pose_matches(self, submitted, current, *, same_action=True) -> bool:
        return (submitted is not None and current is not None
                and (not same_action or submitted[0] is current[0]) and submitted[1:3] == current[1:3]
                and self._ground_speed_stance_matches(submitted[3], current[3]))

    def _ground_speed_input_current(self, frame) -> bool:
        tick, submitted_pose, moving, can_reset, proposed, airborne_stop = frame
        pose = self._ground_speed_pose(airborne_stop=airborne_stop)
        if self._ground_speed_pose_matches(submitted_pose, pose):
            return True
        # An accepted release may be corrected on the same footing before or after send returns.
        grounding = self._server_grounding
        return (not airborne_stop and not moving and can_reset and pose is not None and grounding is not None
                and grounding[:2] == (tick, True) and grounding[2] is self.position
                and pose[:2] == submitted_pose[:2] and pose[2] == submitted_pose[2] + 1
                and self._ground_speed_stance_matches(submitted_pose[3], pose[3])
                and math.dist(grounding[2], proposed) <= .001)

    def _ground_speed_corrected_follow_stop(self, stop) -> bool:
        frame, sequence, boost, world = stop
        if world is None or boost is None or boost is not self._observed_sprint_speed_at:
            return False
        blocks, dimension, epoch = world
        tick, submitted_pose, _, _, proposed, _ = frame
        grounding = self._server_grounding
        pose = self._ground_speed_pose()
        if (pose is None or pose[0] is None or grounding is None or grounding[:2] != (tick, True)
                or grounding[2] is not self.position or pose[:2] != submitted_pose[:2]
                or boost[1] != submitted_pose[1]
                or pose[2] != submitted_pose[2] + 1 or self._position_sequence != sequence + 1
                or not self._ground_speed_stance_matches(submitted_pose[3], pose[3])
                or self._external_motion_position_sequence in (sequence, self._position_sequence)
                or self._teleport_pending is not None or self._pending_landing is not None
                or self._jump_floor_y is not None or self._unconfirmed_ground_release_tick is not None
                or self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch):
            return False
        # The next cleanup slot may have coasted from the corrected position.
        corrected = grounding[2]
        expected = corrected
        if self._tick == tick + 2 and self._ground_speed_inputs:
            later = self._ground_speed_inputs[-1]
            if later[0] != tick + 1 or later[2] or not later[3] or not self._ground_speed_input_current(later):
                return False
            expected = later[4]
        elif self._tick != tick + 1:
            return False
        current = self._input_position
        if current is not expected:
            return False
        vx, _, vz = self._velocity
        tail = (current[0] + vx / (1 - _GROUND_FRICTION), current[1], current[2] + vz / (1 - _GROUND_FRICTION))
        cell = self._foot_cell(proposed)
        points = (proposed, corrected, current, tail)
        if not all(all(map(math.isfinite, point)) and self._foot_cell(point) == cell
                   and abs(point[1] - (cell[1] + 1.62)) <= .001 for point in points):
            return False
        return all(_dry_cruise_stance(blocks, touched)
                   for a, b in zip(points, points[1:])
                   for touched in _walking_sweep(cell[1], a[0], a[2], b[0] - a[0], b[2] - a[2]))

    def _observe_movement_speed(self, packet) -> None:
        speed = movement_speed_attribute(packet)
        if speed is None:
            return
        tick = int(packet.tick)
        if tick and tick < self._movement_speed_tick:
            return

        attr = next(a for a in packet.attribute_data if str(a.name) == "minecraft:movement")
        mods = attr.modifiers
        vanilla = math.isclose(attr.default_value, .10, abs_tol=1e-6)
        walk_speed = math.isclose(speed, .10, abs_tol=1e-6)
        walking = vanilla and not mods and walk_speed
        # A repeated reply cannot become ground evidence after its input pose expires.
        if (walking and tick and tick == self._movement_speed_tick
                and math.isclose(self._movement_speed, .10, abs_tol=1e-6)):
            return
        submitted = next((frame for frame in self._ground_speed_inputs
                          if frame[0] == tick and self._ground_speed_input_current(frame)), None)
        stop = self._ground_stop_input
        request = self._navigation_ground_speed
        requested = walking and request is not None and tick == request.tick
        if requested and (stop is None or submitted is not stop[0] or not self._navigation_speed_stance_current(request)):
            return
        late_stop = corrected_stop = False
        if walk_speed and self._observed_sprint_speed_at is not None:
            released = submitted is not None and (submitted[3] or (submitted[2] and tick == self._sprint_reset_walk_tick))
            if not walking or tick <= self._movement_speed_tick:
                return
            if not released and stop is not None:
                frame, sequence, sprint, _ = stop
                corrected_stop = (frame[0] == tick and any(item is frame for item in self._ground_speed_inputs)
                                  and self._ground_speed_corrected_follow_stop(stop))
                owner = frame[1][0]
                pose = self._ground_speed_pose()
                # A completed action may receive its final speed reply after releasing the lock.
                late_stop = (owner is not None and owner.is_set() and owner is not self._active_done
                             and frame[0] == tick and 0 < self._tick - tick <= self._ground_speed_inputs.maxlen
                             and any(item is frame for item in self._ground_speed_inputs)
                             and self._observed_ground is True and self._teleport_pending is None
                             and not (self._sprinting or self._jump_was_pressed)
                             and self._ground_speed_pose_matches(frame[1], pose, same_action=False)
                             and self._position_sequence == sequence and self._input_position == frame[4]
                             and sprint is self._observed_sprint_speed_at)
            if not (released or late_stop or corrected_stop):
                return

        self._movement_speed = speed
        self._movement_speed_reported = True
        self._movement_speed_tick = max(tick, self._movement_speed_tick)
        self._observed_sprint_speed_at = None
        stamp = tick, self._pose_generation
        if walking:
            if late_stop or corrected_stop or (submitted is not None and submitted[5]):
                # Corrected, airborne, and finished releases establish speed alone.
                return
            if requested:
                request.confirmed = True
                if self._navigation_wake is not None:
                    self._navigation_wake.set()
                return
            previous = self._observed_walk_speed_at
            if previous is None or previous[1] != stamp[1] or tick > previous[0]:
                self._observed_walk_speed_at = stamp
            if self._navigation_wake is not None:
                self._navigation_wake.set()
        elif vanilla and math.isclose(speed, .13, abs_tol=1e-6) and len(mods) == 1:
            b = self.packets.protocol.binding
            mod = mods[0]
            if (str(mod.id) == "d208fc00-42aa-4aad-9276-d5446530de43"
                    and str(mod.name) == "Sprinting speed boost"
                    and mod.operation == b.AttributeModifierOperation.OPERATION_MULTIPLY_TOTAL
                    and mod.operand == b.AttributeOperands.OPERAND_CURRENT
                    and math.isclose(mod.amount, .30, abs_tol=1e-6)):
                self._observed_sprint_speed_at = (*stamp, self._tick, submitted[1] if submitted and submitted[2] else None)

    def _observe_pose_intent(self, flag: int) -> None:
        value = self._actor_flag(flag)
        intent = self._pose_intents.get(flag)
        if intent is not None:
            intent.observe(value)
            if intent.confirmed:
                del self._pose_intents[flag]
        candidate = self._pose_candidate
        if candidate is not None and candidate[0] == flag:
            candidate[1].observe(value)

    def _want_pose_change(self, flag: int, enabled: bool) -> bool:
        intent = self._pose_intents.get(flag)
        current = self._actor_flag(flag) if intent is None else intent.enabled
        return current is not True if enabled else current is True

    async def _send_pose(self, flag, enabled: bool, generation: int) -> int:
        previous = self._pose_intents.get(flag)
        observed = self._actor_flag(flag)
        # On a reversal, an unchanged flag can predate both requests.
        awaiting_opposite = previous is not None and observed is not (not enabled)
        candidate = _PoseIntent(enabled, awaiting_opposite)
        action = ("START_" if enabled else "STOP_") + flag.name
        # Both intents observe packets until the action lock holder learns the send outcome.
        self._pose_candidate = (flag, candidate)
        try:
            tick = await self._send_input(False, manual_input=True, pose_action=action)
        finally:
            self._pose_candidate = None
        if generation == self._pose_generation and not self._changing_dimension:
            if candidate.confirmed:
                self._pose_intents.pop(flag, None)
            else:
                self._pose_intents[flag] = candidate
        return tick

    @property
    def position_observation(self) -> PositionObservation | None:
        return self._position_observation

    def _set_input_origin(self, position: Point | None) -> None:
        if position != self._input_position:
            self._input_origin_revision += 1
        self._input_position = position

    def _accept_position(self, position, source, *, preserved_contact: _IdleFallContact | None = None,
                         preserved_grounding: _PlayerCorrection | None = None,
                         drop_predicted_position_state: bool = False) -> None:
        self._grounded_move_landing = None
        if source != "CorrectPlayerMovePrediction" or drop_predicted_position_state:
            self._jump_descent_correction = None
        self._discard_predicted_jump()
        self._idle_fall_contact = None
        self._idle_fall_release = None
        self._respawn_idle_fall = None
        self._respawn_fall_requests.clear()
        if drop_predicted_position_state or (self._predicted_descent is not None
                and (source != "CorrectPlayerMovePrediction" or self._predicted_descent.landed)):
            self._predicted_descent = None
        self.position = position
        self._position_sequence += 1
        self._position_observation = PositionObservation(position, source, self._position_sequence)
        if preserved_contact is not None and preserved_grounding is not None:
            self._idle_fall_contact = replace(
                preserved_contact, position=position, sequence=self._position_sequence,
                grounding=preserved_grounding,
            )

    def _observe_ground_release(self, grounding: _PlayerCorrection) -> None:
        release_tick = self._unconfirmed_ground_release_tick
        if release_tick is not None:
            self._predicted_ground_release = None
            if _ground_release_confirmed(grounding, release_tick):
                self._unconfirmed_ground_release_tick = None
                self._unpredicted_release_tick = None
            elif (self._unpredicted_release_tick == release_tick and grounding[1]
                    and grounding[0] >= release_tick
                    and abs(grounding[3][0]) < _RELEASE_SETTLE_SPEED
                    and abs(grounding[3][2]) < _RELEASE_SETTLE_SPEED):
                # A release sent without a movement prediction is settled by a
                # grounded receipt for a frame at or after it when the remaining
                # horizontal delta is only the final snap. A moving receipt still
                # leaves the release pending.
                self._unconfirmed_ground_release_tick = None
                self._unpredicted_release_tick = None
            return
        predicted = self._predicted_ground_release
        if predicted is not None and predicted[1] == self._pose_generation and grounding[0] >= predicted[0]:
            self._predicted_ground_release = None
            if not _ground_release_confirmed(grounding, predicted[0]) and not (
                    grounding[1]
                    and abs(grounding[3][0]) < _RELEASE_SETTLE_SPEED
                    and abs(grounding[3][2]) < _RELEASE_SETTLE_SPEED):
                self._unconfirmed_ground_release_tick = predicted[0]

    def _confirm_ground_release_from_grounding(self) -> bool:
        """Clear a stalled release once the server grounds us at the held pose.

        A release is normally confirmed by a correction that reports rest at or
        after the release tick. The server stops correcting once the client's
        prediction agrees, so a release sent without prediction can stay
        pending forever: its neutral hold frames keep the server pose unchanged
        and no confirming correction is produced. Holding the grounded pose the
        server last acknowledged, after the release frame has been sent, proves
        the stop took effect; a receipt at or after the release remains owned by
        the normal observer. A stale vertical delta (for example gravity while
        standing) or a settle-sized horizontal snap must not veto the receipt,
        while a moving horizontal delta still leaves the release pending.
        """
        release_tick = self._unconfirmed_ground_release_tick
        if release_tick is None:
            return True
        grounding = self._server_grounding
        if (grounding is None or not grounding[1] or grounding[2] != self.position
                or abs(grounding[3][0]) >= _RELEASE_SETTLE_SPEED
                or abs(grounding[3][2]) >= _RELEASE_SETTLE_SPEED
                or self._pending_landing is not None or self._jump_floor_y is not None):
            return False
        if grounding[0] >= release_tick:
            # The correction observer confirms these; surviving here means the
            # receipt did not show rest and a later one may still arrive.
            return False
        if self._tick <= release_tick:
            # The release frame itself may still be in flight.
            return False
        self._unconfirmed_ground_release_tick = None
        self._unpredicted_release_tick = None
        return True

    def _on_packet(self, raw, *, startup: bool = False):
        b = self.packets.protocol.binding
        ground_tick = None
        own_exit_pose = False
        landed_by_move = False
        preserved_contact = None
        drop_predicted_position_state = False
        if raw.packet_id == b.DisconnectPacket.ID:
            # A kick may arrive before the transport itself closes.
            self._end_session()
            return
        if self._respawn_pending and raw.packet_id in (
            b.MovePlayerPacket.ID, b.CorrectPlayerMovePredictionPacket.ID, b.ServerPlayerPostMovePositionPacket.ID,
        ):
            return
        if raw.packet_id == b.MovePlayerPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.player_id) != self.player_id:
                return
            own_exit_pose = not packet.riding_id and int(packet.reset_position) != 3
            if self._awaiting_dismount_pose and not own_exit_pose:
                return
            grounding = self._server_grounding
            landed_by_move = (grounding is not None and not grounding[1]
                              and self._is_grounded_move(packet, after_tick=grounding[0]))
            self._observed_ground = bool(packet.on_ground)
            if packet.on_ground:
                self._fall_velocity = None
            if int(packet.reset_position) == 2:
                pitch, yaw = float(packet.rot.x), float(packet.rot.y)
                if math.isfinite(pitch) and math.isfinite(yaw):
                    self._set_facing(pitch, yaw)
                    self._last_submitted_rotation = None
                    self._sending_rotation = None
                self._input_origin_revision += 1
                self._teleport_pending = self._tick
                self._teleport_speed_anchor = int(packet.tick) + 1, self._position_sequence + 1
                self._swim_epoch += 1
                self._swim_submitted = None
                self._water_swim_tick = None
                self._last_correction_tick = self._tick - 1
                self._unconfirmed_ground_release_tick = None
                self._predicted_ground_release = None
                # A teleport supplies the new position before travel runs there.
                if not packet.on_ground:
                    self._observed_ground = None
                self._server_grounding = None
                self._fall_velocity = None
                self._velocity = (0.0, 0.0, 0.0)
                pos = packet.pos
                # A rejected move can reassert the last position and facing.
                if self.position != (float(pos.x), float(pos.y), float(pos.z)):
                    self._move_target = None
                self._finish_jump()
                self._pending_landing = None
                self._sprint_jump_extra = (0.0, 0.0)
        elif raw.packet_id == b.CorrectPlayerMovePredictionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.prediction_type) == 1:
                tick = int(packet.tick)
                boat = self._active_boat()
                if boat is not None and self._boat_input.correction_tick < tick < self._tick:
                    self._boat_input.correction_tick = tick
                    self._entities._apply_boat_correction(boat, packet)
                return
            if int(packet.prediction_type) != 0:
                return
            self._correction_count += 1
            tick = int(packet.tick)
            if tick <= self._last_correction_tick or tick >= self._tick:
                # Stock can pair a teleport with a grounded rest report for the preceding tick.
                # It confirms rest at the new anchor without making that tick a movement correction.
                if (self._teleport_pending is not None and self._teleport_speed_anchor == (tick, self._position_sequence)
                        and self._observed_ground is True and packet.on_ground
                        and self.position == (packet.pos.x, packet.pos.y, packet.pos.z)
                        and not any((packet.pos_delta.x, packet.pos_delta.y, packet.pos_delta.z))):
                    pose = self._ground_speed_pose()
                    if pose is not None:
                        self._teleport_speed_rest = self._position_sequence, pose
                return
            own_exit_pose = self._boat_input is None or tick >= self._boat_input.correction_tick
            if not own_exit_pose:
                return
            self._last_correction_tick = tick
            on_ground = bool(packet.on_ground)
            corrected = (float(packet.pos.x), float(packet.pos.y), float(packet.pos.z))
            zero_delta = not any((packet.pos_delta.x, packet.pos_delta.y, packet.pos_delta.z))
            if not on_ground and zero_delta and self._idle_fall_contact is not None:
                drop_predicted_position_state = True
                contact = self._idle_fall_contact
                position = self._input_position
                if (position is not None and position is contact.position
                        and all(_float32(a) == b for a, b in zip(position, corrected))
                        and self._idle_contact_proven(contact)):
                    preserved_contact = contact
            self._observed_ground = on_ground
            self._velocity = (float(packet.pos_delta.x), float(packet.pos_delta.y), float(packet.pos_delta.z))
            self._fall_velocity = self._velocity[1] if not on_ground and self._velocity[1] < 0 else None
            self._server_grounding = (tick, on_ground, corrected, self._velocity)
            self._observe_ground_release(self._server_grounding)
            if self._observe_travel_position is not None:
                self._observe_travel_position(tick, on_ground, corrected, self._velocity[1])
            if on_ground:
                ground_tick = tick
                if self._jump_start_tick is not None and tick >= self._jump_start_tick:
                    self._finish_jump()
                    self._sprint_jump_extra = (0.0, 0.0)
                if self._pending_landing is not None and _matches_landing(self._pending_landing, tick, packet.pos):
                    self._pending_landing = None
                if self._landing_candidate is not None and _matches_landing(self._landing_candidate, tick, packet.pos):
                    self._landing_candidate = None
        elif raw.packet_id == b.ServerPlayerPostMovePositionPacket.ID:
            packet = self.packets.protocol.decode(raw)
        elif raw.packet_id == b.SetActorMotionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.runtime_id) == self.player_id and any((packet.motion.x, packet.motion.y, packet.motion.z)):
                self._external_motion_position_sequence = self._position_sequence
                self._invalidate_prediction_pose()
            return
        elif raw.packet_id == b.UpdateAttributesPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.runtime_id) == self.player_id:
                self._observe_movement_speed(packet)
            return
        elif raw.packet_id == b.SetActorDataPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if int(packet.id) == self.player_id and (startup or not self._respawn_pending):
                was_crawling = self._actor_flag(b.ActorFlags.CRAWLING)
                observed = swimming_metadata(packet, b)
                stale_swimming = False
                if observed is not None:
                    tick = int(packet.tick)
                    stale_swimming = (self._water_swim_tick is not None
                                      and tick < max(self._water_swim_tick, self._swim_metadata_tick))
                    if not stale_swimming:
                        self._swimming = observed
                        self._swim_metadata_tick = tick
                        if observed and self._grounded_move_landing is not None:
                            self._invalidate_prediction_pose()
                for entry in packet.packed_items.data:
                    index = int(entry.id)
                    if index in (_ACTOR_FLAGS, _ACTOR_FLAGS_EXTENDED) and isinstance(entry.payload, b.DataItemInt64Payload):
                        flags = int(entry.payload.value)
                        if stale_swimming and index == _ACTOR_FLAGS:
                            swim_bit = 1 << int(b.ActorFlags.SWIMMING)
                            flags = (flags & ~swim_bit) | (swim_bit if self._swimming is True else 0)
                        self._actor_flag_words[index] = flags
                        if ((self._predicted_jump_blocks is not None or self._predicted_descent is not None)
                                and self._nonordinary_prediction_flags()):
                            self._invalidate_prediction_pose()
                        flag = b.ActorFlags.GLIDING if index == _ACTOR_FLAGS else b.ActorFlags.CRAWLING
                        self._observe_pose_intent(flag)
                if was_crawling is not True and self._actor_flag(b.ActorFlags.CRAWLING) is True:
                    self._invalidate_prediction_pose()
                if self._predicted_jump is not None and not self._standing_jump_pose():
                    self._discard_predicted_jump()
            return
        elif raw.packet_id == b.RespawnPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if packet.runtime_id not in (0, self.player_id) or packet.state not in (
                b.PlayerRespawnState.SEARCHING_FOR_SPAWN, b.PlayerRespawnState.READY_TO_SPAWN,
            ):
                return
            self._finish_look()
            self._respawn_pending = packet.state == b.PlayerRespawnState.SEARCHING_FOR_SPAWN
            self._flight_start_tick = None
            self._clear_swimming()
            self._teleport_pending = None
            self._last_correction_tick = self._tick - 1
            self._unconfirmed_ground_release_tick = None
            self._server_grounding = None
            self._ground_correction_tick = None
            self._observed_ground = None
            # Before PLAYER_SPAWN, position negotiation and metadata belong
            # to the same newly announced actor. A later spawn replaces it.
            self._clear_pose_observations(keep_actor_flags=startup)
            self._velocity = (0.0, 0.0, 0.0)
            self._clear_manual_input()
            self._clear_horse_input()
            self._finish_jump()
            self._jump_was_pressed = False
            self._pending_landing = None
            self._sprint_jump_extra = (0.0, 0.0)
            if self._respawn_pending:
                self._stop_requested = True
                self._cancel_navigation_edit()
                self._input_position = None
                self._ray_pose_current = False
                self._updated.clear()
                return
        elif raw.packet_id == b.ChangeDimensionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            self._finish_look()
            self._dimension_epoch += 1
            self._flight_start_tick = None
            self._clear_swimming()
            self._ray_pose_current = False
            self._teleport_pending = None
            self._last_correction_tick = self._tick - 1
            self._unconfirmed_ground_release_tick = None
            self._server_grounding = None
            self._ground_correction_tick = None
            self._observed_ground = None
            self._clear_pose_observations()
            self._velocity = (0.0, 0.0, 0.0)
            self._stop_requested = True
            self._cancel_navigation_edit()
            self._clear_manual_input()
            self._clear_horse_input()
            self._finish_jump()
            self._sprint_jump_extra = (0.0, 0.0)
            self._respawn_pending = self._respawn_pending or packet.respawn
            if packet.loading_screen_id is None or self._respawn_pending:
                # A death return may place the player at a temporary loading coordinate.
                self.position = self._input_position = None
                self._position_observation = None
                self._updated.clear()
            else:
                pos = packet.pos
                self._accept_position((float(pos.x), float(pos.y), float(pos.z)), "ChangeDimension")
                self._set_input_origin(self.position)
                self._updated.set()
            return
        else:
            return
        # Keep the correction's pose identity so flight replay can detect a later position update.
        if raw.packet_id == b.CorrectPlayerMovePredictionPacket.ID:
            self._accept_position(
                corrected, "CorrectPlayerMovePrediction", preserved_contact=preserved_contact,
                preserved_grounding=self._server_grounding if preserved_contact is not None else None,
                drop_predicted_position_state=drop_predicted_position_state,
            )
        else:
            if raw.packet_id == b.RespawnPacket.ID:
                source = "Respawn"
            else:
                source = "MovePlayer" if raw.packet_id == b.MovePlayerPacket.ID else "ServerPlayerPostMovePosition"
            self._accept_position((float(packet.pos.x), float(packet.pos.y), float(packet.pos.z)), source)
        if self._observe_travel_position is not None:
            if raw.packet_id == b.MovePlayerPacket.ID and own_exit_pose and int(packet.reset_position) != 2:
                self._observe_travel_position(None, bool(packet.on_ground), self.position, 0.0)
            elif raw.packet_id == b.ServerPlayerPostMovePositionPacket.ID:
                self._observe_travel_position(None, None, self.position, 0.0)
        if raw.packet_id == b.MovePlayerPacket.ID and not own_exit_pose:
            self._observed_feet_ride_epoch = None
        else:
            self._observed_feet_ride_epoch = self._entities._own_unmounted_epoch if self._entities else 0
        self._set_input_origin(self.position)
        if not self._ray_pose_current:
            # The first position in the new dimension supersedes the old step.
            self._pending_landing = None
        self._ray_pose_current = True
        self._ground_correction_tick = ground_tick
        self._awaiting_dismount_pose = False
        if landed_by_move and self._grounded_move_pose():
            self._grounded_move_landing = self._position_observation
        self._updated.set()
        if self._boat_input is not None:
            boat = self._active_boat()
            if boat is not None:
                self._boat_input.player_pose_anchor = boat if own_exit_pose else None

    async def wait_for_position_sync(self, timeout: float | None = 15) -> tuple[float, float, float]:
        """Wait for a server position, or fail promptly if the stream is lost."""
        if self._owned_dry is not None and not self._owned_dry.allows_ordinary_input():
            raise PermissionError("owned navigation requires a current observed pose")
        if not self._updated.is_set() and hasattr(self.packets, "wait_for_packet"):
            b = self.packets.protocol.binding
            positions = (
                b.MovePlayerPacket.ID, b.CorrectPlayerMovePredictionPacket.ID,
                b.ServerPlayerPostMovePositionPacket.ID, b.RespawnPacket.ID,
            )
            # The packet observer updates _updated before wait_for_packet's
            # matching observer runs. Keep the event wait as well, so a
            # position delivered while registering the waiter is not lost.
            received = asyncio.create_task(self.packets.wait_for_packet(
                positions, timeout=timeout, match=lambda _raw: self._updated.is_set(),
            ))
            updated = asyncio.create_task(self._updated.wait())
            try:
                done, _ = await asyncio.wait(
                    (received, updated), return_when=asyncio.FIRST_COMPLETED
                )
                if received in done:
                    await received  # Propagate timeout or packet-stream failure.
            finally:
                received.cancel()
                updated.cancel()
                await asyncio.gather(received, updated, return_exceptions=True)
        else:
            async with asyncio.timeout(timeout):
                await self._updated.wait()
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._respawn_pending:
            raise ConnectionError("movement is waiting for the player to respawn")
        return self.position

    @property
    def input_position(self) -> tuple[float, float, float] | None:
        """Current input origin, rebased by each server position observation."""
        return self._input_position

    def _actor_interaction_origin(self) -> tuple[float, float, float]:
        self._require_input()
        position = self._input_position
        if not self._ray_pose_current or position is None or not all(map(math.isfinite, position)):
            raise RuntimeError("player position is not synchronized")
        return position

    @property
    def observed_feet_position(self) -> tuple[float, float, float] | None:
        """Latest trusted server position in the current dimension, at feet height."""
        position = self.position
        if (position is None or not self._can_send_input or self.raycast_pose[0] is None
                or not all(map(math.isfinite, position))):
            return None
        ride_epoch = self._entities._own_unmounted_epoch if self._entities else 0
        if ride_epoch is None or self._observed_feet_ride_epoch != ride_epoch:
            return None
        x, y, z = position
        return x, y - 1.62, z

    @property
    def swimming(self) -> bool | None:
        return self._swimming

    @property
    def state(self) -> MovementState:
        feet = None
        if self._input_position is not None:
            x, y, z = self._input_position
            feet = (x, y - 1.62, z)
        moving = not self._stationary_motion()
        flags = self.packets.protocol.binding.ActorFlags
        contact = self._idle_fall_contact
        predicted_support_contact = (True if contact is not None and self._idle_contact_proven(contact)
                                     else None)
        return MovementState(feet, self._velocity, self._observed_ground, self._correction_count,
                             moving, self._sprint_key, self._sprinting, self._sneaking,
                             self._actor_flag(flags.GLIDING), self._actor_flag(flags.CRAWLING),
                             predicted_support_contact)

    def _capture_simulation_state(self, blocks, body_size: tuple[float, float]) -> PlayerSimulationState | None:
        observation = self._position_observation
        if (observation is None or observation.source not in ("MovePlayer", "CorrectPlayerMovePrediction")
                or observation.position != self._input_position or self._input_source is not None
                or self._unconfirmed_ground_release_tick is not None
                or self._action_lock.locked() or self._active_done is not None or self._sending_rotation is not None
                or self._look_submission is not None or self._teleport_pending is not None
                or self._jump_floor_y is not None or self._pending_landing is not None
                or self._jump_was_pressed or self._move_target is not None
                or any(self._manual_vector or ()) or self._held_controls or any(self._sprint_jump_extra)
                or self._sneaking or self._sprint_key or self._sprinting or self._sprint_release_pending
                or self._pose_candidate is not None or self._pose_intents or self._pending_glide_starts
                or (self._swim_submitted is not None and self._swim_submitted[1])
                or not math.isclose(self._movement_speed, 0.1, abs_tol=1e-6, rel_tol=0)):
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if self._actor_flag(flags.SPRINTING) is not False or self._entity_cursor_pose() is None:
            return None
        rest_velocity = ground_velocity = (0.0, 0.0, 0.0)
        if observation.source == "CorrectPlayerMovePrediction":
            grounding = self._server_grounding
            if (grounding is None or self._ground_correction_tick != self._last_correction_tick
                    or grounding[:3] != (self._last_correction_tick, True, observation.position)):
                return None
            # A neutral frame can clear local velocity even while prediction is paused.
            ground_velocity = grounding[3]
            vx, vy, vz = ground_velocity
            # Grounded vanilla corrections can carry one tick of idle gravity in pos_delta.
            if vx or vz or (vy and not math.isclose(vy, -0.0784, abs_tol=1e-6)):
                return None
        if self._velocity not in (rest_velocity, ground_velocity):
            return None
        x, eye_y, z = observation.position
        yaw = self._rotation[1]
        if not math.isfinite(yaw):
            return None
        return _capture_simulation_pose(blocks, (x, eye_y - 1.62, z), body_size, yaw)

    @property
    def raycast_pose(self) -> tuple[tuple[float, float, float] | None, tuple[float, float]]:
        """Eye and rotation used to form a client input frame."""
        eye = self._input_position if self._ray_pose_current and self._boat_input is None else None
        return eye, self._rotation

    def _stationary_motion(self, *, navigation_owned=False) -> bool:
        # Public/interaction callers count active navigation as moving, even
        # between its frames. Only its own synchronous launch may examine rest.
        owner = (self._active_done is not None and self._action_lock.locked()
                 if navigation_owned else self._active_done is None)
        return (owner and self._move_target is None
                and self._unconfirmed_ground_release_tick is None
                and not any(self._manual_vector or ())
                and not any(abs(value) >= _REST_SPEED for value in self._velocity))

    def _stationary_interaction_pose(self, *, survival: bool, navigation_owned=False) -> tuple[int, int, Point] | None:
        """Common local input guard, without granting a support or action receipt."""
        state = self.state
        feet = state.feet_position
        if (feet is None or not all(map(math.isfinite, feet))
                or not self._stationary_motion(navigation_owned=navigation_owned)
                or self._ordinary_prediction_pose() is None or not survival
                or self._input_source is not None or self._incompatible_pose()
                or self._gliding_or_crawling() or self._swimming or state.sneaking
                or state.sprint_key_down or state.sprinting
                or self._boat_input is not None or self._horse_input is not None
                or self._awaiting_dismount_pose
                or self._held_controls or self._sprint_release_pending or self._sneak_release_pending
                or self._teleport_pending is not None or self._pending_landing is not None
                or self._jump_floor_y is not None or self._jump_was_pressed
                or self._fall_velocity is not None or any(self._sprint_jump_extra)
                or self._position_sequence == self._external_motion_position_sequence):
            return None
        return self._pose_generation, self._prediction_pose_revision, feet

    def _supported_stationary_input(self, blocks, *, survival: bool, input_owned=False, navigation_owned=False) -> tuple[int, int, Point] | None:
        """Prove ordinary dry support beneath the current stopped input feet."""
        pose = self._stationary_interaction_pose(survival=survival, navigation_owned=navigation_owned)
        if pose is None:
            return None
        state = self.state
        observation = self.position_observation
        if (observation is None or observation.position != self.position
                or observation.sequence != self._position_sequence):
            return None
        if state.on_ground is None:
            # An accepted position can anchor later ordinary input steps. The
            # current geometry is checked below; an old report cannot be
            # substituted for the input feet or promoted to server ground.
            if (self._stop_requested or observation.source not in ("Respawn", "MovePlayer")
                    or self._unreported_ground_pose(blocks) is None):
                return None
        eye, read = self._capture_stationary_block_input(blocks, allow_predicted_support=True, input_owned=input_owned,
                                                       navigation_owned=navigation_owned)
        current, feet = read()
        if not current or feet != pose[2] or eye is None:
            return None
        x, y, z = self._foot_cell(eye)
        floor = (x, y - 1, z)
        revision = blocks._navigation_revision
        if (max(abs(feet[0] - x - .5), abs(feet[2] - z - .5)) > .12
                or abs(feet[1] - y) > .025
                or blocks._dry_full_support(floor, ordinary_friction=True) is not True
                or blocks.observed_block_collision_boxes(floor) != (_UNIT_BOX,)
                or blocks._level_walk_clearance(feet, feet) is not True
                or blocks._navigation_revision != revision
                or self.position_observation != observation
                or self.state.on_ground is not state.on_ground
                or self._stationary_interaction_pose(survival=survival, navigation_owned=navigation_owned) != pose
                or read() != (True, feet)):
            return None
        return pose

    def _fixed_mining_stance(self, blocks, *, survival: bool, input_owned=False) -> tuple[int, int, Point] | None:
        """Client pose witness for mining without further movement."""
        pose = self._stationary_interaction_pose(survival=survival)
        if pose is None:
            return None
        state = self.state
        if state.on_ground is True or state.predicted_support_contact is True:
            # The existing fixed-target caller checks support and clearance.
            return pose
        return self._supported_stationary_input(blocks, survival=survival, input_owned=input_owned)

    def _stationary_mining_pose(self):
        eye, rotation = self.raycast_pose
        if (eye is None or not all(map(math.isfinite, eye)) or self._jump_floor_y is not None
                or self._unconfirmed_ground_release_tick is not None):
            return None
        directions = self._manual_directions()
        if directions is not None and (any(directions) or self._velocity[0] or self._velocity[2]):
            return None
        dx, dz = self._sprint_jump_extra
        if dx or dz:
            # Sprint-jump drag can outlive any change to the float32 input position.
            x, y, z = eye
            vec = self.packets.protocol.binding.Vec3
            if vec(x=x + dx, y=y, z=z + dz) != vec(x=x, y=y, z=z):
                return None
        return eye, rotation

    def _entity_input_cursor_pose(self) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
        """Current ordinary input ray, distinct from the observed grounded head."""
        eye, rotation = self.raycast_pose
        if (eye is None or not self._can_send_input or self._teleport_pending is not None
                or self._awaiting_dismount_pose or self._horse_input is not None
                or self._position_sequence == self._external_motion_position_sequence
                or self._incompatible_pose() or self._gliding_or_crawling() or self._swimming):
            return None
        return eye, rotation

    def _entity_cursor_pose(self) -> tuple[tuple[float, float, float], tuple[float, float]] | None:
        """Observed ordinary player head position and current input facing."""
        feet = self.observed_feet_position
        if feet is None or self._observed_ground is not True:
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if any(self._actor_flag(flag) is not False
               for flag in (flags.RIDING, flags.GLIDING, flags.SWIMMING, flags.SLEEPING, flags.CRAWLING)):
            return None
        sneaking = self._actor_flag(flags.SNEAKING)
        if sneaking != self._sneaking:
            return None
        x, y, z = feet
        return (x, y + (1.17 if sneaking else _STANDING_HEAD_HEIGHT), z), self._rotation

    @property
    def rotation(self) -> tuple[float, float]:
        """Local pitch and yaw in degrees used to form subsequent input."""
        return self._rotation

    def _finish_look(self, tick: int | None = None) -> None:
        look, self._look_submission = self._look_submission, None
        if look is not None and not look.waiter.done():
            look.waiter.set_result(tick)

    def _set_facing(self, pitch: float, yaw: float) -> None:
        self._finish_look()
        self._rotation = (pitch, yaw)

    def set_rotation(self, pitch: float, yaw: float) -> None:
        if self._owned_dry is not None:
            self._require_input()
        self._set_facing(*_finite_rotation(pitch, yaw))

    async def set_rotation_and_wait(
        self, pitch: float, yaw: float, *, max_step: tuple[float, float] | None = None,
        timeout: float | None = 15,
    ) -> int | None:
        target = _finite_rotation(pitch, yaw)
        return await self._wait_for_facing(lambda: target, max_step, timeout)

    async def look_at(
        self, target: tuple[float, float, float], *, origin: tuple[float, float, float] | None = None,
    ) -> tuple[float, float]:
        """Set the facing direction for subsequent input; return (pitch, yaw)."""
        if self._input_position is None:
            await self.wait_for_position_sync()
        return self._aim_at(target, origin)

    async def look_at_and_wait(
        self, target: tuple[float, float, float], *, timeout: float | None = 15,
        origin: tuple[float, float, float] | None = None,
        max_step: tuple[float, float] | None = None,
    ) -> int | None:
        """Return the submitted input tick, or None if another action superseded the aim."""
        return await self._wait_for_facing(lambda: self._rotation_towards(target, origin), max_step, timeout)

    async def _wait_for_facing(
        self, resolve: Callable[[], tuple[float, float]], max_step: tuple[float, float] | None, timeout: float | None,
    ) -> int | None:
        ticker = self._ticker
        if ticker is None:
            raise RuntimeError("movement has not started")
        limits = _look_steps(max_step)
        async with asyncio.timeout(timeout):
            self._require_input()
            if self._input_position is None:
                await self.wait_for_position_sync(timeout=None)
            self._require_input()
            target = _finite_rotation(*resolve())
            waiter = asyncio.get_running_loop().create_future()
            look = _LookSubmission(waiter, target, limits)
            if limits is None:
                self._set_facing(*target)
            else:
                start = self._last_submitted_rotation or self._rotation
                if self._sending_rotation is None:
                    look.step(start)
                else:
                    # The next frame will use the in-flight facing only if the send succeeds.
                    try:
                        look.step(self._sending_rotation)
                    except ValueError:
                        look.step(start)
                self._finish_look()
            self._look_submission = look
            try:
                await asyncio.wait((waiter, ticker), return_when=asyncio.FIRST_COMPLETED)
                if waiter.done():
                    return waiter.result()
                if not ticker.cancelled():
                    ticker.result()
                raise ConnectionError("movement input stopped")
            finally:
                if self._look_submission is look:
                    self._look_submission = None
                if waiter.done() and not waiter.cancelled():
                    waiter.exception()  # A precision failure can race with caller cancellation.
                else:
                    waiter.cancel()

    def _aim_at(
        self, target: tuple[float, float, float], origin: tuple[float, float, float] | None = None,
    ) -> tuple[float, float]:
        self.set_rotation(*self._rotation_towards(target, origin))
        return self._rotation

    def _rotation_towards(
        self, target: tuple[float, float, float], origin: tuple[float, float, float] | None,
    ) -> tuple[float, float]:
        x, y, z = self._input_position if origin is None else origin
        dx, dy, dz = (target[0] - x, target[1] - y, target[2] - z)
        yaw = math.degrees(math.atan2(-dx, dz))
        pitch = math.degrees(-math.atan2(dy, math.hypot(dx, dz)))
        return pitch, yaw

    async def _send_input(self, forward: bool, item_use_transaction=None, block_actions=(),
                          sneak_changed: bool = False, jump_pressed: bool = False,
                          backward: bool = False, strafe: int = 0,
                          missed_swing: bool = False,
                          flight_switch: bool | None = None,
                          before_send: Callable[[], None] | None = None,
                          supplied: ForwardInput | None = None,
                          move_vector: tuple[float, float] | None = None,
                          jump_surface: Callable[[float, float], float | None] | None = None,
                          swim_change: bool | None = None,
                          pose_action: str | None = None,
                          landing_target: tuple[float, frozenset[tuple[int, int]]] | None = None,
                          jump_edge: bool = True, flight: _FlightInput | None = None,
                          validate_step: Callable[
                              [tuple[float, float, float], tuple[float, float, float]], None
                          ] | None = None,
                          constrain_horizontal: Callable[[Point, Point], tuple[float, float]] | None = None,
                          walk_height: Callable[[float, float], float] | None = None,
                          manual_input: bool = False, control_update: _ManualControlUpdate | None = None,
                          track_stationary_jump: bool = False, _flight_toggle: bool = False,
                          predict_grounded: bool = False, _ascent_takeoff_speed: float | None = None,
                          track_controls: bool = False, on_transport_send: Callable[[int], None] | None = None,
                          descent_blocks: "Blocks | None" = None, descent_footing: _PredictedDescent | None = None,
                          collision_motion: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None,
                          ordinary_step: PlayerSimulationState | None = None, hold_position: bool = False,
                          idle_fall: bool = False, tread_fall: bool = False, ice_cruise: bool = False,
                          request_sprint_stop: bool = False, follow_stop_blocks: "Blocks | None" = None,
                           before_direction_submit: Callable[[], None] | None = None,
                           track_ground_release: bool = False):
        """Submit one predicted frame; only a later server observation proves acceptance."""
        self._require_input()
        if self._owned_dry is not None:
            while (remaining := self._selected_input_earliest_ns - perf_counter_ns()) > 0:
                await asyncio.sleep(remaining / 1_000_000_000)
                self._require_input()
        release_before = self._unconfirmed_ground_release_tick
        respawn_idle = (idle_fall and manual_input and control_update is None and ordinary_step is None
                        and not (hold_position or forward or backward or strafe or jump_pressed or any(move_vector or ()))
                        and not (item_use_transaction or block_actions or supplied or flight or pose_action))
        if not respawn_idle and self._respawn_idle_fall is not None:
            self._abandon_respawn_idle_fall(self._respawn_idle_fall, self._tick)
        respawn_fall = await self._prepare_respawn_idle_fall() if respawn_idle else None
        # A normal terrain write can coincide with a real dimension/respawn
        # event. Do not build an input from the old pose after such a yield.
        if idle_fall and not self._can_send_input:
            return self._tick
        if respawn_fall is not None:
            ordinary_step = respawn_fall.frames[0]
        elif respawn_idle and release_before is None and self._unconfirmed_ground_release_tick is not None:
            hold_position = True
        sneaking, sprint_key, release_sprint = self._sneaking, self._sprint_key, self._sprint_release_pending
        held = self._held_controls
        if control_update is not None:
            sneaking = control_update.sneaking
            sprint_key = control_update.sprint_key
            release_sprint = control_update.release_sprint
            held = control_update.held
            sneak_changed = sneaking != self._sneaking
        sneak_changed |= self._sneak_release_pending and not sneaking
        if manual_input or control_update is not None:
            move_vector = self._manual_directions(control_update)
            if "jump" in held:
                jump_pressed = True
                jump_edge = not self._jump_was_pressed
        b = self.packets.protocol.binding
        origin = self._input_position
        fall_pose = None
        tread_release = None
        ordinary_fall_carry = False
        fall_motion = self._velocity
        idle_contact = self._idle_contact_at(self._predicted_jump_blocks) if idle_fall else self._idle_fall_contact
        if idle_fall and idle_contact is None and respawn_fall is None:
            fall = self._idle_fall_step()
            if fall is not None:
                tread_release = self._idle_fall_release
                fall_velocity = self._velocity[1]
                if fall is False:
                    hold_position = True
                else:
                    ordinary_step = fall
                    ordinary_fall_carry = (tread_release.forward is None if tread_release is not None
                                           else bool(fall_motion[0] or fall_motion[2]))
                blocks = self._predicted_jump_blocks
                fall_pose = (blocks, blocks.dimension_id, blocks._navigation_revision,
                             self._ordinary_prediction_pose(), self._position_sequence, self._server_grounding)
        tick = self._tick
        generation = self._pose_generation
        correction_tick = self._last_correction_tick
        teleport_pending = self._teleport_pending
        original_jump_tick = self._jump_start_tick
        jump_tick = original_jump_tick
        jump_floor = self._jump_floor_y
        active_surface = self._jump_surface
        jump_velocity = self._jump_velocity
        grounding = self._server_grounding
        descent_correction = self._jump_descent_correction
        landing_blocks = self._predicted_jump_blocks
        if (idle_fall and not jump_pressed and not (forward or backward or strafe or any(move_vector or ()))
                and jump_floor is not None and active_surface is None and original_jump_tick is not None
                and (jump_velocity <= 0 or descent_correction is not None)
                and original_jump_tick <= correction_tick and grounding is not None
                and grounding[:2] == (correction_tick, False) and grounding[2] is origin
                and math.isfinite(grounding[3][1]) and landing_blocks is not None
                and self._standard_ground_motion(landing_blocks) and self._ordinary_prediction_pose() is not None):
            # Once a jump is descending, neutral frames can follow a corrected trajectory.
            jump_velocity = grounding[3][1]
            descent_correction = grounding
        initial_jump_velocity = jump_velocity
        reached_jump_floor = False
        sprint_jump_extra = self._sprint_jump_extra
        glide_press = pose_action == "START_GLIDING"
        previous_rotation = self._rotation
        look = self._look_submission
        rotation = previous_rotation
        if look is not None:
            try:
                rotation = look.step(self._last_submitted_rotation or previous_rotation)
            except ValueError as error:
                # End only the turn. Regular input continues at the current facing.
                self._look_submission = None
                look.waiter.set_exception(error)
                look = None
        pitch, yaw = rotation
        y_rad = math.radians(yaw)
        p_rad = math.radians(pitch)
        boat = self._active_boat()
        descent = self._current_descent()
        neutral = not (forward or backward or strafe or any(move_vector or ()))
        if descent is not None and (
            boat is not None or flight is not None or flight_switch is not None or _flight_toggle
            or self._horse_input is not None or supplied is not None or jump_pressed or pose_action is not None
            or swim_change is not None or sneaking or sprint_key or sneak_changed or walk_height is not None
            or block_actions or item_use_transaction is not None or collision_motion is not None
            or ordinary_step is not None or hold_position
            or not (neutral or descent_footing is descent
                    or (descent_blocks is descent.blocks and descent.position is None))
        ):
            self._predicted_descent = descent = None
        if descent_footing is not None and (descent is not descent_footing or not descent.landed):
            raise _StraightWalkUnsafe
        descent_speed = None
        descent_terrain_revision = None
        descent_dx = descent_dz = 0.0
        if descent is not None and descent.position is not None:
            if move_vector is None:
                move_vector = (0.0, 0.0)
            predict_grounded |= descent.landed
        if not self._prediction_enabled:
            if (forward or backward or strafe or any(move_vector or ()) or jump_pressed
                    or flight is not None or flight_switch is not None or glide_press or swim_change is True
                    or supplied is not None or boat is not None or self._horse_input is not None):
                self._require_prediction()
            if origin is None:
                raise RuntimeError("player position is not synchronized")
            # The active input anchor can be newer than the last server report.
            next_pos = origin
            dx = dy = dz = 0.0
            next_velocity = (dx, dy, dz)
            direction, scale = 0, 1.0
            sprinting, sprint_changed = False, self._sprinting
        elif flight is not None:
            if origin is None or boat is not None:
                raise RuntimeError("flight requires a synchronized unmounted player")
            x, y, z = origin
            strafe, direction = flight.vector
            scale = 1.0
            forward, backward = direction > 0.01, direction < -0.01
            sprinting, sprint_changed = False, self._sprinting
            jump_pressed = flight.vertical > 0
            jump_edge = not self._jump_was_pressed
            (dx, dy, dz), next_velocity = flight.step(self._velocity)
            next_pos = (x + dx, y + dy, z + dz)
        elif boat is None:
            if origin is None:
                raise RuntimeError("player position is not synchronized")
            x, y, z = origin
            direction = 1 if forward else -1 if backward else 0
            scale = 0.3 if sneaking else 1.0
            if move_vector is None:
                sprinting = sprint_key and forward and not sneaking
            else:
                strafe, direction = move_vector
                sprinting = ((sprint_key or (self._sprinting and not release_sprint))
                             and direction >= _SPRINT_FORWARD_THRESHOLD and not sneaking)
                forward, backward = scale * direction > 0.01, scale * direction < -0.01
            sprint_changed = sprinting != self._sprinting
            step = (0.09 if supplied is None else supplied.distance) * scale * (1.3 if sprinting else 1.0)
            if move_vector is not None:
                grounded = (self._observed_ground is not False or predict_grounded) and jump_floor is None
                step = (_ICE_ACCELERATION if ice_cruise and grounded
                        else _manual_acceleration(self._movement_speed, grounded, sprinting) * scale)
            dx, dz = _horizontal_delta(strafe, direction, y_rad, step, scale)
            if move_vector is not None:
                dx += self._velocity[0]
                dz += self._velocity[2]
            if jump_pressed and jump_floor is None:
                jump_floor = y
                jump_tick = tick
                active_surface = jump_surface
                jump_velocity = _JUMP_TAKEOFF_SPEED
                if _ascent_takeoff_speed is not None:
                    jump_velocity = _ascent_takeoff_speed
                elif ((manual_input or control_update is not None)
                        and self._observed_ground is True and self._teleport_pending is None
                        and self.observed_feet_position is not None and not self._swimming
                        and not self._incompatible_pose() and not self._gliding_or_crawling()
                        and self._jump_boost_level is not None):
                    level = self._jump_boost_level()
                    if level is not None:
                        jump_velocity += _JUMP_BOOST_PER_LEVEL * level
                if sprinting:
                    # Sprint-jump takeoff adds a forward impulse of 0.2.
                    jump_dx, jump_dz = -math.sin(y_rad) * 0.2, math.cos(y_rad) * 0.2
                    if move_vector is None:
                        sprint_jump_extra = (jump_dx, jump_dz)
                    else:
                        dx += jump_dx
                        dz += jump_dz
            dx += sprint_jump_extra[0]
            dz += sprint_jump_extra[1]
            next_y = y
            if descent is not None and descent.position is not None:
                coast = 1.0
                if descent.landed:
                    coast = 1 / (1 - _GROUND_FRICTION)
                else:
                    next_y, descent_speed = _jump_step(y, descent.eye_y, descent.fall_speed)
                    if next_y == descent.eye_y:
                        # The contact frame uses air drag and subsequent frames use ground drag.
                        coast += _AIR_FRICTION / (1 - _GROUND_FRICTION)
                descent_dx, descent_dz = dx * coast, dz * coast
                if not descent.supports(origin, dx=descent_dx, dz=descent_dz):
                    self._predicted_descent = descent = None
                    if not neutral:
                        raise _StraightWalkUnsafe
                    dx = dz = 0.0
                    next_y = y
                else:
                    descent_terrain_revision = descent.blocks._navigation_revision
            finish_jump = glide_press
            if glide_press:
                assert self._fall_velocity is not None
                next_y += self._fall_velocity
            elif jump_floor is not None:
                next_y, next_jump_velocity = _jump_step(y, jump_floor, jump_velocity)
                surface_y = active_surface(x + dx, z + dz) if jump_velocity <= 0 and active_surface is not None else None
                if surface_y is not None and y >= surface_y >= next_y:
                    next_y = surface_y
                    finish_jump = True
                elif next_y <= jump_floor:
                    reached_jump_floor = jump_velocity < 0 and y > jump_floor
                    finish_jump = True
                else:
                    jump_velocity = next_jump_velocity
            if finish_jump:
                jump_tick = jump_floor = active_surface = None
                jump_velocity = 0.0
            if walk_height is not None:
                next_y = walk_height(x + dx, z + dz)
            dy = next_y - y
            if constrain_horizontal is not None:
                next_x, next_z = constrain_horizontal(origin, (x + dx, next_y, z + dz))
                dx, dz = next_x - x, next_z - z
            # The launch frame uses ground friction; airborne frames use air friction.
            friction = 0.546 if jump_floor is None or y == jump_floor else 0.91
            sprint_jump_extra = tuple(v * friction for v in sprint_jump_extra)
            next_pos = (x + dx, next_y, z + dz)
            if move_vector is None:
                next_velocity = (dx, dy, dz)
            else:
                if ice_cruise and grounded:
                    vx, vz = (v if abs(v) >= _ICE_REST_SPEED else 0.0 for v in
                              (dx * _ICE_RETENTION, dz * _ICE_RETENTION))
                else:
                    vx, vz = _horizontal_velocity(dx, dz, grounded)
                next_velocity = (vx, dy, vz)
        else:
            if forward or backward or strafe or jump_pressed or supplied is not None or pose_action is not None:
                raise RuntimeError("boat input owns movement")
            strafe, direction = self._boat_input.directions
            scale = 1.0
            forward = direction > 0
            sprinting, sprint_changed = False, self._sprinting
            # BDS simulates the paddles from movement input. Repeat the latest
            # authoritative boat pose and velocity independently of the camera.
            next_pos = boat.position
            dx, dy, dz = boat.boat_velocity
        if hold_position:
            # Input can be released without advancing a pose that needs a server correction.
            collision_motion = origin, self._velocity
            jump_tick = jump_floor = active_surface = None
            jump_velocity = 0.0
        elif ordinary_step is not None:
            px, py, pz = ordinary_step.feet_position
            collision_motion = (px, py + 1.62, pz), ordinary_step.velocity
            if ordinary_step.on_ground:
                jump_tick = jump_floor = active_surface = None
                jump_velocity = 0.0
        if (horse_directions := self._horse_directions()) is not None:
            # The server drives the horse from the input vectors. Keep the ordinary player pose and delta.
            scale = 1.0
            strafe, direction = horse_directions
            forward, backward = direction > 0, direction < 0
        if collision_motion is not None:
            next_pos, next_velocity = collision_motion
            dx, dy, dz = (b - a for a, b in zip(origin, next_pos))
        movement = b.Vec2(x=scale * strafe, y=scale * direction)
        flags = ([b.PlayerAuthInputPacket.InputData.UP] if forward else
                 [b.PlayerAuthInputPacket.InputData.DOWN] if backward else [])
        side_threshold = 0 if move_vector is None and flight is None else 0.01
        if scale * strafe > side_threshold:
            flags.append(b.PlayerAuthInputPacket.InputData.LEFT)
        elif scale * strafe < -side_threshold:
            flags.append(b.PlayerAuthInputPacket.InputData.RIGHT)
        if sneaking:
            flags.extend((
                b.PlayerAuthInputPacket.InputData.SNEAKING,
                b.PlayerAuthInputPacket.InputData.SNEAK_DOWN,
                b.PlayerAuthInputPacket.InputData.SNEAK_CURRENT_RAW,
                b.PlayerAuthInputPacket.InputData.WANT_DOWN,
            ))
        if sprinting:
            flags.append(b.PlayerAuthInputPacket.InputData.SPRINTING)
        if sprint_key and boat is None:
            flags.append(b.PlayerAuthInputPacket.InputData.SPRINT_DOWN)
        if sprint_changed or ((release_sprint or request_sprint_stop) and not sprinting):
            flags.append(
                b.PlayerAuthInputPacket.InputData.START_SPRINTING
                if sprinting else b.PlayerAuthInputPacket.InputData.STOP_SPRINTING
            )
        if swim_change is not None:
            flags.append(b.PlayerAuthInputPacket.InputData.START_SWIMMING if swim_change else
                         b.PlayerAuthInputPacket.InputData.STOP_SWIMMING)
        jump_down = jump_pressed or glide_press
        if jump_down:
            flags.extend((
                b.PlayerAuthInputPacket.InputData.JUMPING,
                b.PlayerAuthInputPacket.InputData.JUMP_DOWN,
                b.PlayerAuthInputPacket.InputData.JUMP_CURRENT_RAW,
                b.PlayerAuthInputPacket.InputData.WANT_UP,
            ))
            if jump_edge:
                flags.append(b.PlayerAuthInputPacket.InputData.JUMP_PRESSED_RAW)
            if flight is None and jump_pressed and dy > 0 and jump_floor is not None and y == jump_floor:
                flags.append(b.PlayerAuthInputPacket.InputData.START_JUMPING)
        elif self._jump_was_pressed:
            flags.append(b.PlayerAuthInputPacket.InputData.JUMP_RELEASED_RAW)
        if pose_action is not None:
            flags.append(getattr(b.PlayerAuthInputPacket.InputData, pose_action))
        if sneak_changed:
            flags.extend((
                (b.PlayerAuthInputPacket.InputData.START_SNEAKING,
                 b.PlayerAuthInputPacket.InputData.SNEAK_PRESSED_RAW)
                if sneaking else
                (b.PlayerAuthInputPacket.InputData.STOP_SNEAKING,
                 b.PlayerAuthInputPacket.InputData.SNEAK_RELEASED_RAW)
            ))
        if item_use_transaction is not None:
            flags.append(b.PlayerAuthInputPacket.InputData.PERFORM_ITEM_INTERACTION)
        if block_actions:
            flags.append(b.PlayerAuthInputPacket.InputData.PERFORM_BLOCK_ACTIONS)
        if missed_swing:
            flags.append(b.PlayerAuthInputPacket.InputData.MISSED_SWING)
        if flight_switch is not None:
            input_data = b.PlayerAuthInputPacket.InputData
            flags.append(input_data.START_FLYING if flight_switch else input_data.STOP_FLYING)
        if flight is not None and flight.vertical:
            input_data = b.PlayerAuthInputPacket.InputData
            flags.append(input_data.ASCEND if flight.vertical > 0 else input_data.DESCEND)
        if teleport_pending is not None:
            flags.append(b.PlayerAuthInputPacket.InputData.HANDLED_TELEPORT)
        if supplied is not None:
            flags.append(b.PlayerAuthInputPacket.InputData.VERTICAL_COLLISION)
        if boat is not None:
            flags.append(b.PlayerAuthInputPacket.InputData.IS_IN_CLIENT_PREDICTED_VEHICLE)
        delta_x, delta_y, delta_z = next_velocity if flight is not None else (dx, dy, dz)
        packet = b.PlayerAuthInputPacket(
            rot=b.Vec2(x=pitch, y=yaw),
            pos=b.Vec3(x=next_pos[0], y=next_pos[1], z=next_pos[2]),
            move=movement,
            y_head_rot=yaw,
            input_data=flags,
            input_mode=b.InputMode.TOUCH,
            play_mode=b.ClientPlayMode.NORMAL,
            new_interaction_model=b.NewInteractionModel.TOUCH,
            interact_rotation=b.Vec2(x=pitch, y=yaw),
            client_tick=tick,
            pos_delta=b.Vec3(x=delta_x, y=delta_y, z=delta_z),
            item_use_transaction=item_use_transaction,
            item_stack_request=None,
            player_block_actions=[
                b.PlayerBlockActionData(
                    player_action_type=getattr(b.PlayerActionType, action),
                    pos=b.BlockPos(x=pos[0], y=pos[1], z=pos[2]),
                    facing=face,
                )
                for action, pos, face in block_actions
            ] or None,
            vehicle_rot=None if boat is None else b.Vec2(x=boat.boat_rotation[0], y=boat.boat_rotation[1]),
            client_predicted_vehicle=None if boat is None else boat.entity_id,
            analog_move_vector=movement,
            camera_orientation=b.Vec3(
                x=-math.sin(y_rad) * math.cos(p_rad),
                y=-math.sin(p_rad),
                z=math.cos(y_rad) * math.cos(p_rad),
            ),
            raw_move_vector=movement,
        )
        # No packet can be dispatched between this hook and entering send().
        if before_send is not None:
            before_send()
        if validate_step is not None:
            validate_step(origin, next_pos)
        speed_request = self._navigation_ground_speed
        moves = bool(movement.x or movement.y or jump_down or next_pos != origin)
        leaves_speed_stance = speed_request is not None and moves
        position_sequence = self._position_sequence

        if leaves_speed_stance and not self._navigation_speed_walk_current(speed_request):
            raise _NavigationGroundSpeedLost
        blocks = self._predicted_jump_blocks
        stationary = move_vector in (None, (0.0, 0.0)) and not (forward or backward or strafe)
        jump_contact = None
        if (idle_fall and stationary and reached_jump_floor and blocks is not None
                and original_jump_tick is not None and original_jump_tick <= correction_tick < tick
                and self._observed_ground is False and grounding is not None and descent_correction is grounding
                and grounding[:2] == (correction_tick, False) and grounding[2] is self.position
                and grounding[2][1] > next_pos[1] + _POSE_TOLERANCE and math.isfinite(grounding[3][1])
                and initial_jump_velocity < dy - _POSE_TOLERANCE and self._standard_ground_motion(blocks)):
            pose = self._ordinary_prediction_pose()
            if pose is not None:
                terrain = blocks._new_navigation_terrain_reads()
                with blocks._track_navigation_terrain(terrain):
                    if self._jump_landing_proven(blocks, origin, next_pos, (dx, initial_jump_velocity, dz)):
                        jump_contact = pose, blocks.dimension_id, grounding, terrain

        idle_coast = idle_fall and idle_contact is not None and next_pos != origin
        coast_terrain = None
        if idle_coast and next_pos[1] == origin[1]:
            coast_origin = origin[0], origin[1] - 1.62, origin[2]
            coast_end = next_pos[0], next_pos[1] - 1.62, next_pos[2]
            terrain = blocks._new_navigation_terrain_reads()
            with blocks._track_navigation_terrain(terrain):
                if blocks._level_walk_clearance(coast_origin, coast_end) is True:
                    coast_terrain = terrain

        track_launch = (track_stationary_jump and bool(self._predicted_landing_observers) and blocks is not None
                        and jump_tick == tick and not self._jump_was_pressed and self._input_source is None
                        and stationary and self._velocity == (0.0, 0.0, 0.0)
                        and self._standing_jump_pose() and self._observed_ground is True
                        and origin == self.position
                        and (next_pos[0], next_pos[2]) == (origin[0], origin[2])
                        and blocks._stationary_jump_terrain(origin, next_pos))
        predicted_jump = self._predicted_jump
        if predicted_jump is not None:
            launch = predicted_jump.launch
            if (predicted_jump.tick != original_jump_tick or boat is not None or flight is not None or glide_press
                    or active_surface is not None or walk_height is not None or supplied is not None
                    or not stationary or not self._standing_jump_pose()
                    or (next_pos[0], next_pos[2]) != (launch[0], launch[2])
                    or not blocks._stationary_jump_terrain(launch, next_pos)):
                self._discard_predicted_jump()
                predicted_jump = None
            elif next_pos[1] > predicted_jump.swept_to[1]:
                predicted_jump.swept_to = next_pos
        launch_candidate = None
        if track_launch:
            # Position, pose and session observers can invalidate the launch during the send.
            launch_candidate = self._predicted_jump = _PredictedJump(tick, origin, next_pos)
            launch_candidate.stop_watching = blocks._watch_stationary_jump_terrain(
                origin, lambda: launch_candidate.swept_to, self._discard_predicted_jump,
            )
        prediction_blocks = None
        prediction_pose = None
        if (blocks is not None and boat is None and flight is None and not _flight_toggle
                and flight_switch is None and supplied is None and not glide_press and teleport_pending is None):
            prediction_pose = self._ordinary_prediction_pose()
            if prediction_pose is not None and _prediction_terrain_known(blocks, origin):
                prediction_blocks = blocks
        # Reserve the tick so that a correction for this frame can be observed during send().
        self._tick += 1
        # An early correction can settle the candidate while the send is pending.
        self._landing_candidate = (tick, *landing_target) if landing_target is not None else None
        descent_candidate = None
        if descent_blocks is not None and self._landing_candidate is not None:
            pose = self._ordinary_prediction_pose()
            if pose is not None:
                descent_candidate = self._predicted_descent = _PredictedDescent(
                    self._landing_candidate, (math.floor(origin[0]), math.floor(origin[2])),
                    descent_blocks, descent_blocks.dimension_id, pose,
                )
        self._sending_rotation = rotation
        stop_sprint = b.PlayerAuthInputPacket.InputData.STOP_SPRINTING in flags
        # The last server ground bit can predate a locally submitted takeoff.
        airborne_stop = stop_sprint and (
            self._observed_ground is False or jump_floor is not None or reached_jump_floor
            or (hold_position and original_jump_tick is not None)
            or (ordinary_step is not None and not ordinary_step.on_ground)
        )
        speed_pose = self._ground_speed_pose(airborne_stop=airborne_stop)
        speed_input = None
        ground_stop = None
        if speed_pose is not None and stop_sprint:
            moving = bool(movement.x or movement.y or jump_down)
            speed_input = (tick, speed_pose, False, True, next_pos, airborne_stop)
            if not moving and not airborne_stop and self._observed_ground is True and teleport_pending is None:
                world = (None if follow_stop_blocks is None else
                         (follow_stop_blocks, follow_stop_blocks.dimension_id, self._dimension_epoch))
                ground_stop = speed_input, self._position_sequence, self._observed_sprint_speed_at, world
        elif (speed_pose is not None and boat is None and flight is None and not sneaking and not jump_down
              and jump_floor is None and self._horse_input is None and supplied is None
              and not glide_press and swim_change is not True):
            moving = max(abs(strafe), abs(direction)) > 1e-12
            idle_release = not moving and speed_pose[0] is None
            if moving or idle_release or validate_step is not None:
                # A checked approach can already be sending walk inputs with the boost released.
                boost = self._observed_sprint_speed_at
                checked_walk = not sprinting and (idle_release or (validate_step is not None
                                and (not moving or (boost is not None
                                     and self._ground_speed_pose_matches(boost[3], speed_pose)))))
                speed_input = (tick, speed_pose, moving, checked_walk, next_pos, False)

        direction_guard = (before_direction_submit
                           if movement.x or movement.y or jump_down or swim_change is True else None)
        ground_release_pose = None
        if (track_ground_release and stationary and not jump_down and jump_floor is None
                and teleport_pending is None
                and (self._observed_ground is True or (predict_grounded and idle_contact is not None
                                                       and self._idle_contact_current(idle_contact)))
                and (validate_step is not None or next_pos == origin)
                and max(abs(next_velocity[0]), abs(next_velocity[2]))
                < (_ICE_REST_SPEED if ice_cruise else _REST_SPEED)):
            ground_release_pose = self._ordinary_prediction_pose()
        leaves_ground_release = self._predicted_ground_release is not None and (
            not stationary or jump_down or flight is not None or swim_change is True or boat is not None
        )
        may_have_sent = False
        track_tread_fall = (tread_fall or (tread_release is not None and ordinary_step is not None)
                            or ordinary_fall_carry or respawn_fall is not None)

        def current_fall_carry():
            fall_blocks, dimension, revision, pose, sequence, grounding = fall_pose
            return (self._idle_fall_allowed(fall_blocks) and self._input_position is origin
                    and self._velocity == fall_motion and fall_blocks.dimension_id == dimension
                    and self._ordinary_prediction_pose() == pose and self._position_sequence == sequence
                    and self._last_correction_tick == correction_tick and self._server_grounding is grounding
                    and self._idle_fall_release is tread_release and fall_blocks._navigation_revision == revision)

        transport_started = False
        try:
            if moves and not leaves_speed_stance and direction_guard is None:
                self._ground_speed_moved_sequence = position_sequence
            if (direction_guard is not None or track_controls or on_transport_send is not None
                    or track_tread_fall or leaves_speed_stance or leaves_ground_release):
                def mark_input_submission():
                    nonlocal may_have_sent, transport_started
                    if direction_guard is not None:
                        direction_guard()
                    if ordinary_fall_carry and not current_fall_carry():
                        raise _IdleFallStale
                    if respawn_fall is not None and not self._respawn_idle_fall_current(respawn_fall):
                        raise _IdleFallStale
                    if leaves_speed_stance and not self._navigation_speed_walk_current(speed_request):
                        raise _NavigationGroundSpeedLost
                    if leaves_speed_stance or (direction_guard is not None and moves):
                        self._ground_speed_moved_sequence = position_sequence
                    may_have_sent = track_controls
                    transport_started = True
                    if on_transport_send is not None:
                        on_transport_send(tick)
                    if leaves_ground_release:
                        self._predicted_ground_release = None

                await self._send_typed_input(packet, before_send=mark_input_submission)
            else:
                await self._send_typed_input(packet)
            if tread_fall:
                self._idle_fall_release = None
            # An asynchronous transport may suspend before enqueueing the frame.
            if speed_input is not None and (self._ground_speed_input_current(speed_input)
                    or ground_stop is not None and self._ground_speed_corrected_follow_stop(ground_stop)):
                self._ground_speed_inputs.append(speed_input)
                if ground_stop is not None:
                    self._ground_stop_input = ground_stop
            if leaves_speed_stance and speed_request is self._navigation_ground_speed:
                self._navigation_ground_speed = None
            if generation == self._pose_generation and self._teleport_pending == teleport_pending:
                self._last_submitted_rotation = rotation
                if look is not None:
                    # A frame already in the transport can land after a wait ends.
                    if self._rotation is previous_rotation:
                        self._rotation = rotation
                    if look is self._look_submission and rotation == look.target:
                        self._finish_look(tick)
            landing = self._landing_candidate
        except _IdleFallStale:
            # No stale frame was enqueued. Let the next ordinary idle input
            # reconsider the latest accepted position/terrain.
            if respawn_fall is not None:
                self._abandon_respawn_idle_fall(respawn_fall, tick)
            return tick
        except (Exception, asyncio.CancelledError) as error:
            cancelled_before_transport = (isinstance(error, asyncio.CancelledError) and not transport_started
                                          and asyncio.current_task().cancelling())
            target_lost_before_transport = isinstance(error, _FollowTargetLost) and not transport_started
            if respawn_fall is not None:
                self._abandon_respawn_idle_fall(respawn_fall, tick, uncertain=transport_started)
            if track_tread_fall and not (cancelled_before_transport or target_lost_before_transport):
                # A failed write can be an external rejection or leave delivery unknown.
                # Suspend the coast until a fresh server report confirms the stop.
                self._idle_fall_release = None
                if (generation == self._pose_generation and not self._changing_dimension
                        and self._teleport_pending == teleport_pending):
                    grounding = self._server_grounding
                    if (grounding is None or grounding[2] is not self.position
                            or not _ground_release_confirmed(grounding, tick)):
                        self._unconfirmed_ground_release_tick = tick
                        self._unpredicted_release_tick = tick
            if (may_have_sent and generation == self._pose_generation and not self._changing_dimension
                    and self._teleport_pending == teleport_pending):
                # A supplied transport can accept a packet and still be awaiting when interrupted.
                # Keep its release and grounding obligations without committing a predicted move.
                self._sprint_release_pending |= sprinting
                self._jump_was_pressed |= jump_down
                if landing_target is not None:
                    self._pending_landing = self._landing_candidate
            self._discard_predicted_jump()
            if self._predicted_descent is descent_candidate:
                self._predicted_descent = None
            if idle_coast and self._idle_fall_contact is idle_contact:
                self._idle_fall_contact = None
            raise
        finally:
            self._sending_rotation = None
            self._landing_candidate = None
        if generation != self._pose_generation or self._changing_dimension:
            self._discard_predicted_jump()
            self._predicted_descent = None
            return tick
        if (ground_release_pose is not None and self._predicted_ground_release is None
                and self._unconfirmed_ground_release_tick is None and self._teleport_pending is None
                and ground_release_pose == self._ordinary_prediction_pose()):
            # Keep the first checked neutral frame that predicted rest. A delayed
            # correction for it still matters after subsequent neutral frames.
            self._predicted_ground_release = tick, generation
            grounding = self._server_grounding
            if grounding is not None and grounding[2] is self.position:
                self._observe_ground_release(grounding)
        if respawn_fall is not None and not self._respawn_idle_fall_current(respawn_fall):
            self._abandon_respawn_idle_fall(respawn_fall, tick, uncertain=True)
            return tick
        if fall_pose is not None:
            if ordinary_fall_carry and not current_fall_carry():
                # The frame may have reached transport, but its local proof is
                # no longer current. Do not commit or publish its contact.
                if self._idle_fall_release is tread_release:
                    self._idle_fall_release = None
                if (self._pose_generation == generation and self._position_sequence == fall_pose[4]
                        and self._server_grounding is fall_pose[5] and self._last_correction_tick == correction_tick):
                    self._unconfirmed_ground_release_tick = tick
                    self._unpredicted_release_tick = tick
                return tick
            fall_blocks, dimension, revision, pose, sequence, grounding = fall_pose
            if (not self._idle_fall_allowed(fall_blocks) or self._input_position is not origin
                    or fall_blocks.dimension_id != dimension or self._ordinary_prediction_pose() != pose
                    or self._position_sequence != sequence or self._last_correction_tick != correction_tick
                    or self._server_grounding is not grounding or self._idle_fall_release is not tread_release):
                return tick
            if ordinary_step is not None and fall_blocks._navigation_revision != revision:
                updated = self._idle_fall_step()
                if (not isinstance(updated, PlayerSimulationState)
                        or (updated.feet_position, updated.velocity, updated.on_ground)
                        != (ordinary_step.feet_position, ordinary_step.velocity, ordinary_step.on_ground)):
                    return tick
        if control_update is not None:
            # The transport accepted this frame. Publish its held keys before yielding.
            self._held_controls = held
            self._manual_vector = control_update.vector
            self._sneaking = sneaking
            self._sprint_key = sprint_key
        if flight_switch is True or swim_change is True:
            self._grounded_move_landing = None
        if boat is None:
            if self._input_position is origin:
                self._set_input_origin(next_pos)
                if next_pos != origin:
                    self._grounded_move_landing = None
            if self._last_correction_tick == correction_tick:
                self._velocity = next_velocity
        if respawn_fall is not None and self._respawn_idle_fall is respawn_fall and self._input_position is next_pos:
            # The transport accepted this frame and the observation/read proof
            # survived it. Continue only from the committed local input pose.
            self._respawn_idle_fall = (replace(respawn_fall, position=next_pos, velocity=next_velocity,
                                               frames=respawn_fall.frames[1:])
                                       if len(respawn_fall.frames) > 1 else None)
        if fall_pose is not None and ordinary_step is not None and self._input_position is next_pos:
            settled = ordinary_step.on_ground and next_velocity == (0., 0., 0.)
            if ordinary_fall_carry and tread_release is None:
                if (ordinary_step.on_ground and next_pos[1] - origin[1] > fall_velocity + 1e-9
                        and fall_blocks._level_walk_clearance(ordinary_step.feet_position,
                                                              ordinary_step.feet_position) is True):
                    # A collision has now actually been submitted. Confirm its
                    # stationary contact with the next checked neutral frame.
                    self._idle_fall_release = _IdleFallRelease(
                        next_pos, next_velocity, pose, grounding, ordinary_step.feet_position[1],
                        frozenset(cell[::2] for cell in _walking_footprint(
                            self._foot_cell(next_pos)[1], next_pos[0], next_pos[2])),
                        None, True, revision)
            else:
                if tread_release is not None:
                    self._idle_fall_release = (None if settled else replace(
                        tread_release, position=next_pos, velocity=next_velocity, grounded=ordinary_step.on_ground,
                    ))
                if (settled and (tread_release is not None or next_pos[1] - origin[1] > fall_velocity + 1e-9)
                        and fall_blocks._level_walk_clearance(ordinary_step.feet_position, ordinary_step.feet_position) is True):
                    if ordinary_fall_carry:
                        self._remember_idle_contact(fall_blocks, next_pos, pose, full_footprint=True)
                    else:
                        self._idle_fall_contact = _IdleFallContact(fall_blocks, dimension, pose, sequence, grounding, next_pos)
        elif (idle_contact is not None and (idle_fall or self._active_done is None and idle_contact.terrain is not None)
              and idle_contact.position is origin
              and self._idle_fall_contact is idle_contact and self._input_position is next_pos):
            if ((next_pos == origin and next_velocity == (0., 0., 0.))
                    or coast_terrain is not None and blocks._navigation_terrain_current(coast_terrain)):
                self._transfer_idle_contact(idle_contact, next_pos)
            elif idle_coast:
                self._idle_fall_contact = None
        self._sprinting = sprinting
        self._sneak_release_pending = False
        self._sprint_release_pending = False
        if self._jump_was_pressed and not jump_down:
            self._jump_release_clock_tick = self._clock.tick
        self._jump_was_pressed = jump_down
        if self._teleport_pending != teleport_pending:
            self._discard_predicted_jump()
            return tick
        self._teleport_pending = None
        if landing is not None:
            self._pending_landing = landing
        if descent_candidate is not None and self._predicted_descent is descent_candidate and landing is None:
            self._predicted_descent = None
        if (descent is not None and descent.position is origin and self._predicted_descent is descent
                and self._input_position is next_pos and self._last_correction_tick == correction_tick):
            if (self._ordinary_prediction_pose() == descent.pose
                    and descent.blocks.dimension_id == descent.dimension
                    and (descent_terrain_revision == descent.blocks._navigation_revision
                         or descent.supports(origin, dx=descent_dx, dz=descent_dz))):
                descent.position = next_pos
                if descent_speed is not None:
                    descent.fall_speed = descent_speed
                    if descent.landed and self._pending_landing is descent.landing:
                        self._pending_landing = None
                        self._fall_velocity = None
            else:
                self._predicted_descent = None
        if boat is not None or flight is not None or self._jump_start_tick != original_jump_tick:
            self._discard_predicted_jump()
            return tick
        if jump_tick == tick and self._server_grounding is not None and self._server_grounding[:2] == (tick, True):
            # A correction can settle a new jump before it is committed.
            self._sprint_jump_extra = (0.0, 0.0)
        else:
            self._jump_start_tick = jump_tick
            self._jump_floor_y = jump_floor
            self._jump_surface = active_surface
            self._jump_velocity = jump_velocity
            self._sprint_jump_extra = sprint_jump_extra
            if jump_floor is None or jump_tick != original_jump_tick:
                self._jump_descent_correction = None
            elif (descent_correction is not None and descent_correction is self._server_grounding
                    and self._input_position is next_pos and self._position_sequence == position_sequence
                    and prediction_pose is not None and self._ordinary_prediction_pose() == prediction_pose):
                self._jump_descent_correction = descent_correction
        if jump_contact is not None:
            pose, dimension, grounding, terrain = jump_contact
            if (self._position_sequence == position_sequence and self._server_grounding is grounding
                    and self._input_position is next_pos and blocks.dimension_id == dimension
                    and self._ordinary_prediction_pose() == pose and blocks._navigation_terrain_current(terrain)):
                self._remember_idle_contact(blocks, next_pos, pose)
        if launch_candidate is not None and self._predicted_jump is launch_candidate:
            if (self._input_position is not next_pos or self._jump_start_tick != tick
                    or not self._standing_jump_pose() or not blocks._stationary_jump_terrain(origin, next_pos)):
                self._discard_predicted_jump()
        if predicted_jump is not None and self._predicted_jump is predicted_jump:
            if self._input_position is not next_pos or not self._standing_jump_pose():
                self._discard_predicted_jump()
            elif reached_jump_floor:
                self._discard_predicted_jump()
                if blocks._stationary_jump_terrain(launch, predicted_jump.swept_to):
                    x, y, z = next_pos
                    self._publish_predicted_landing(PredictedLanding(predicted_jump.tick, tick, (x, y - 1.62, z)))
        if (self._prediction_observers and prediction_blocks is not None and self._input_position is next_pos
                and self._last_correction_tick == correction_tick and prediction_pose == self._ordinary_prediction_pose()
                and _prediction_terrain_known(prediction_blocks, origin)
                and (origin == next_pos or _prediction_terrain_known(prediction_blocks, next_pos))):
            PacketConnection._notify(self._prediction_observers.values(), PredictionStep(tick, next_pos))
        return tick

    async def _release_input(self, move_vector=None, *, _expected_epoch: int | None = None):
        def can_release() -> bool:
            return self._can_send_input and (_expected_epoch is None or self._dimension_epoch == _expected_epoch)

        if can_release():
            await self._send_input(False, move_vector=move_vector)
            await asyncio.sleep(0.05)
            if can_release():
                await self._send_input(False, move_vector=move_vector)

    @staticmethod
    def _jump_landing_proven(blocks, origin: Point, position: Point, motion: Point) -> bool:
        # The legacy jump floor clamps Y even over missing terrain or empty space.
        # Re-run the submitted frame with unclamped descent and observed collision.
        feet = origin[0], origin[1] - 1.62, origin[2]
        start = _capture_pose(blocks, feet, (.6, 1.8), 0., ordinary=True, on_ground=False, velocity=motion)
        if not isinstance(start, PlayerSimulationState):
            return False
        step = _simulate_dry_step(start, PlayerSimulationControls())
        end = position[0], position[1] - 1.62, position[2]
        return (isinstance(step, PlayerSimulationState) and step.on_ground
                and math.dist(step.feet_position, end) <= _POSE_TOLERANCE)

    def _respawn_idle_fall_origin(self, blocks):
        observation = self.position_observation
        if (blocks is None or observation is None or observation.source != "Respawn"
                or observation.position is not self.position or observation.sequence != self._position_sequence
                or self._observed_ground is not None or self._server_grounding is not None
                or self._active_done is not None or self._input_source is not None or self._move_target is not None
                or self._held_controls or any(self._manual_vector or ()) or self._idle_fall_release is not None
                or self._sprint_release_pending or self._sneak_release_pending
                or self._boat_input is not None or self._horse_input is not None or self._awaiting_dismount_pose
                or not self._standard_ground_motion(blocks)):
            return None
        return self._unreported_ground_pose(blocks)

    def _respawn_idle_fall_current(self, attempt: _RespawnIdleFall) -> bool:
        return (self._respawn_idle_fall is attempt and self._predicted_jump_blocks is attempt.blocks
                and self.position_observation is attempt.observation and self._dimension_epoch == attempt.epoch
                and self._respawn_idle_fall_origin(attempt.blocks) == attempt.pose
                and self._dry_prediction_pose(self._ordinary_prediction_pose()) == attempt.prediction_pose
                and self._input_position is attempt.position and self._velocity == attempt.velocity
                and attempt.blocks._navigation_terrain_current(attempt.terrain))

    def _abandon_respawn_idle_fall(self, attempt: _RespawnIdleFall, tick: int, *, uncertain=False):
        if self._respawn_idle_fall is not attempt:
            return
        self._respawn_idle_fall = None
        if (self.position_observation is attempt.observation and self._dimension_epoch == attempt.epoch
                and (uncertain or attempt.position is not attempt.observation.position
                     or attempt.velocity != (0., 0., 0.))):
            self._unconfirmed_ground_release_tick = tick
            self._unpredicted_release_tick = tick

    async def _prepare_respawn_idle_fall(self) -> _RespawnIdleFall | None:
        previous = self._respawn_idle_fall
        if previous is not None:
            if self._respawn_idle_fall_current(previous):
                return previous
            self._abandon_respawn_idle_fall(previous, self._tick)
            return None
        blocks = self._predicted_jump_blocks
        pose = self._respawn_idle_fall_origin(blocks)
        observation = self.position_observation
        if (pose is None or observation is None or self._input_position is not observation.position
                or self._velocity != (0., 0., 0.)):
            return None
        x, eye_y, z = self._input_position
        feet = (x, eye_y - 1.62, z)
        if abs(feet[1] - round(feet[1])) <= _POSE_TOLERANCE:
            return None
        prediction_pose = self._dry_prediction_pose(self._ordinary_prediction_pose())
        if prediction_pose is None:
            return None
        reads = blocks._new_navigation_terrain_reads()
        with blocks._track_navigation_terrain(reads), blocks._track_missing_sections() as missing:
            terrain = _capture_terrain(blocks, feet, (.6, 1.8), ordinary=True)
            normalized = _collision_pose(terrain, feet)
            if normalized is not None and math.dist(normalized, feet) <= _POSE_TOLERANCE:
                start = _capture_pose(blocks, normalized, (.6, 1.8), self._rotation[1],
                                      ordinary=True, on_ground=False)
                if isinstance(start, PlayerSimulationState):
                    coast = _ordinary_coast(start, feet[1] - 1.)
                    if isinstance(coast, tuple) and coast:
                        landing = coast[-1][1]
                        fx, fy, fz = landing.feet_position
                        if (landing.on_ground and landing.velocity == (0., 0., 0.)
                                and _POSE_TOLERANCE < feet[1] - fy <= 1.
                                and blocks._level_walk_clearance(landing.feet_position, landing.feet_position) is True
                                and all(_dry_cruise_stance(blocks, cell) for cell in _walking_footprint(
                                    math.floor(fy + _POSE_TOLERANCE), fx, fz))):
                            self._respawn_idle_fall = _RespawnIdleFall(
                                blocks, observation, self._dimension_epoch, pose, prediction_pose,
                                reads, self._input_position, self._velocity, tuple(frame for _, frame in coast))
                            return self._respawn_idle_fall
        # Only actual missing local snapshot sections, at most one submitted
        # request per idle tick; never wait for a response on the input clock.
        # The dry integrator's possible body sweep spans at most one block
        # down plus its collision halo (0.5 above / 1/16 below a cell).
        lower = tuple(math.floor(value) >> 4 for value in (
            x - _PLAYER_HALF_WIDTH - _POSE_TOLERANCE, feet[1] - 1. - .5 - _POSE_TOLERANCE,
            z - _PLAYER_HALF_WIDTH - _POSE_TOLERANCE))
        upper = tuple(math.floor(value) >> 4 for value in (
            x + _PLAYER_HALF_WIDTH + _POSE_TOLERANCE, feet[1] + 1.8 + .0625 + _POSE_TOLERANCE,
            z + _PLAYER_HALF_WIDTH + _POSE_TOLERANCE))
        for section in sorted(missing):
            cx, sy, cz = section
            if (not all(a <= v <= b for a, v, b in zip(lower, section, upper, strict=True))
                    or section in self._respawn_fall_requests or blocks._section_observed(section)
                    or len(self._respawn_fall_requests) >= 8):
                continue
            position = cx << 4, sy << 4, cz << 4
            state = blocks._requestable_column(position)
            if state is None or not state.announced or sy in state.requested or sy in state.pending:
                continue
            self._respawn_fall_requests.add(section)
            state.pending.add(sy)
            epoch = self._dimension_epoch
            try:
                await blocks.request_sub_chunk(position)
            except ConnectionError:
                if epoch == self._dimension_epoch and not self._changing_dimension:
                    raise
            finally:
                state.pending.discard(sy)
            break
        return None

    def _idle_fall_allowed(self, blocks, *, walking=False, read_only=False) -> bool:
        grounding = self._server_grounding
        return not (blocks is None or self._predicted_jump_blocks is not blocks
                or (not walking and self._active_done is not None) or self._observed_ground is not False
                or self._teleport_pending is not None or self._unconfirmed_ground_release_tick is not None
                or self._pending_landing is not None or self._predicted_descent is not None
                or self._jump_floor_y is not None or self._jump_was_pressed or "jump" in self._held_controls
                or self._boat_input is not None or self._horse_input is not None or self._awaiting_dismount_pose
                or (self._entities is not None and self._entities.vehicle() is not None)
                or self._position_sequence == self._external_motion_position_sequence
                or grounding is None or grounding[1] or grounding[2] is not self.position
                or (not walking and self._fall_velocity is None) or self._ordinary_prediction_pose() is None
                or not self._standard_ground_motion(blocks)
                or ((any(self._manual_vector or ()) or self._move_target is not None)
                    if read_only else any(self._manual_directions() or ())))

    def _idle_contact_current(self, contact: _IdleFallContact, *, read_only=False) -> bool:
        return (self._idle_fall_contact is contact
                and self._idle_fall_allowed(contact.blocks, walking=True, read_only=read_only)
                and contact.blocks.dimension_id == contact.dimension and self._ordinary_prediction_pose() == contact.pose
                and (contact.terrain is None or contact.blocks._navigation_terrain_current(contact.terrain))
                and self._position_sequence == contact.sequence and self._server_grounding is contact.grounding)

    def _idle_contact_proven(self, contact: _IdleFallContact) -> bool:
        if not self._idle_contact_current(contact, read_only=True):
            return False
        position = self._input_position
        if position is not contact.position:
            return False
        x, eye_y, z = contact.position
        feet = x, eye_y - 1.62, z
        # A state read must not seed a caller-owned navigation terrain token.
        with contact.blocks._track_navigation_terrain(None):
            return contact.blocks._level_walk_clearance(feet, feet) is True

    def _remember_idle_contact(self, blocks, position, pose, *, full_footprint=False) -> None:
        if not self._idle_fall_allowed(blocks, walking=True) or self._input_position is not position:
            return
        x, y, z = position
        feet = x, y - 1.62, z
        terrain = blocks._new_navigation_terrain_reads()
        with blocks._track_navigation_terrain(terrain):
            if blocks._level_walk_clearance(feet, feet) is not True:
                return
            if full_footprint and not all(_dry_cruise_stance(blocks, cell) for cell in _walking_footprint(
                    self._foot_cell(position)[1], x, z)):
                return
        self._idle_fall_contact = _IdleFallContact(blocks, blocks.dimension_id, pose, self._position_sequence,
                                                   self._server_grounding, position, terrain)

    def _idle_contact_at(self, blocks, level=None) -> _IdleFallContact | None:
        contact = self._idle_fall_contact
        if contact is None or contact.blocks is not blocks:
            return None
        if self._idle_contact_current(contact) and self._input_position is contact.position:
            x, eye, z = contact.position
            feet = x, eye - 1.62, z
            if blocks._level_walk_clearance(feet, feet) is True:
                if level is None or abs(feet[1] - level) <= _POSE_TOLERANCE:
                    return contact
                return None
        self._idle_fall_contact = None
        return None

    def _transfer_idle_contact(self, contact: _IdleFallContact, position: Point) -> None:
        if self._idle_contact_current(contact):
            x, eye, z = position
            feet = x, eye - 1.62, z
            blocks, terrain = contact.blocks, contact.terrain
            refresh = terrain is not None and position != contact.position
            if refresh:
                terrain = blocks._new_navigation_terrain_reads()
            with blocks._track_navigation_terrain(terrain) if refresh else nullcontext():
                clear = blocks._level_walk_clearance(feet, feet)
            if clear is True:
                self._idle_fall_contact = replace(contact, position=position, terrain=terrain)
                return
        if self._idle_fall_contact is contact:
            self._idle_fall_contact = None

    def _idle_fall_step(self) -> PlayerSimulationState | Literal[False] | None:
        blocks = self._predicted_jump_blocks
        release = self._idle_fall_release
        if not self._idle_fall_allowed(blocks):
            self._idle_fall_release = None
            return None
        if release is not None:
            if (release.position is self._input_position and release.grounding is self._server_grounding
                    and release.pose == self._ordinary_prediction_pose()):
                if release.forward is None:
                    # Only coast on the exact dry floor just reached by a
                    # submitted collision step. Never turn this into authority.
                    if (not release.grounded or release.revision != blocks._navigation_revision
                            or self._velocity != release.velocity):
                        self._idle_fall_release = None
                        return False
                    x, eye_y, z = release.position
                    state = _capture_pose(blocks, (x, eye_y - 1.62, z), (.6, 1.8), self._rotation[1],
                                          ordinary=True, on_ground=True, velocity=release.velocity)
                    if not isinstance(state, PlayerSimulationState):
                        return False
                    step = _simulate_dry_step(state, PlayerSimulationControls())
                    if (not isinstance(step, PlayerSimulationState) or not step.on_ground
                            or step.feet_position[1] != release.floor
                            or not all(cell[::2] in release.columns for cell in _walking_footprint(
                                self._foot_cell(release.position)[1], step.feet_position[0], step.feet_position[2]))
                            or blocks._level_walk_clearance(state.feet_position, step.feet_position) is not True):
                        return False
                    return step
                vx, _, vz = release.velocity
                dx, dz = release.forward
                # Only the low-speed carry along the verified tread is modeled on release.
                if vx * dx + vz * dz < 0 or abs(vx * dz - vz * dx) >= _REST_SPEED:
                    return False
                x, eye_y, z = release.position
                state = _capture_pose(blocks, (x, eye_y - 1.62, z), (.6, 1.8), self._rotation[1],
                                      ordinary=True, on_ground=release.grounded, velocity=release.velocity)
                if not isinstance(state, PlayerSimulationState):
                    return False
                coast = _ordinary_coast(state, release.floor)
                if not coast or any((math.floor(step.feet_position[0]), math.floor(step.feet_position[2]))
                                    not in release.columns for _, step in coast):
                    return False
                return coast[0][1]
            self._idle_fall_release = None
        vx, vy, vz = self._velocity
        if (not all(map(math.isfinite, (vx, vy, vz))) or vy >= 0
                or math.hypot(vx, vz) >= _REST_SPEED / _GROUND_FRICTION):
            return None
        if -vy > _JUMP_GRAVITY * _JUMP_VERTICAL_DRAG / (1 - _JUMP_VERTICAL_DRAG) + _POSE_TOLERANCE:
            return False
        x, eye_y, z = self._input_position
        feet = x, eye_y - 1.62, z
        if not all(map(math.isfinite, feet)):
            return None
        def sweep(point, delta):
            lower = math.floor(point[1] + delta - .5 - _POSE_TOLERANCE)
            start = _capture_pose(blocks, point, (.6, 1.8), self._rotation[1], ordinary=True, on_ground=False,
                                  velocity=(0., delta, 0.),
                                  terrain_origin=(math.floor(x) - 2, lower, math.floor(z) - 2))
            if not isinstance(start, PlayerSimulationState):
                return False
            return _simulate_dry_step(start, PlayerSimulationControls(), gravity=0., vertical_drag=1.)

        lower = math.floor(feet[1] + vy - .5 - _POSE_TOLERANCE)
        upper = math.ceil(feet[1] + 1.8 + .0625)
        if vx or vz:
            # Scope this new carry to a real current falling correction and
            # its immediately provable landing; don't extrapolate unknown
            # airborne lateral travel or reuse stale reported velocity.
            grounding = self._server_grounding
            if (grounding is None or self._input_position is not grounding[2]
                    or self._velocity != grounding[3]):
                return None
            if upper - lower > _CAPTURE_HEIGHT:
                return False
            terrain_origin = math.floor(x) - 2, lower, math.floor(z) - 2
            terrain = _capture_terrain(blocks, feet, (.6, 1.8), ordinary=True, origin=terrain_origin)
            normalized = _collision_pose(terrain, feet)
            if normalized is None or math.dist(feet, normalized) > _POSE_TOLERANCE:
                return False
            start = _capture_pose(blocks, normalized, (.6, 1.8), self._rotation[1], ordinary=True,
                                  on_ground=False, velocity=(vx, vy, vz), terrain_origin=terrain_origin)
            if not isinstance(start, PlayerSimulationState):
                return False
            step = _simulate_dry_step(start, PlayerSimulationControls())
            if not isinstance(step, PlayerSimulationState):
                return False
            if not step.on_ground:
                return None
            if blocks._level_walk_clearance(step.feet_position, step.feet_position) is not True:
                return False
            return step
        # A terminal-speed sweep can span eight layers. Clip it in geometric
        # order using bounded snapshots, then apply gravity once for this tick.
        if upper - lower > _CAPTURE_HEIGHT:
            step = sweep(feet, vy / 2)
            if isinstance(step, PlayerSimulationState) and not step.on_ground:
                step = sweep(step.feet_position, feet[1] + vy - step.feet_position[1])
        else:
            step = sweep(feet, vy)
        if not isinstance(step, PlayerSimulationState):
            return False
        if step.on_ground:
            return step
        return replace(step, velocity=(0., _jump_step(feet[1], -math.inf, vy)[1], 0.))

    async def _send_typed_input(self, packet, *, before_send=None):
        """One transport seam for ordinary inputs and exact owned frames."""
        owner_args = {} if self._input_owner is None else {"_input_owner": self._input_owner}
        if before_send is not None:
            owner_args["_before_send"] = before_send
        await self.packets.send(packet, **owner_args)
        if self._owned_dry is not None:
            self._selected_input_earliest_ns = perf_counter_ns() + TICK_PERIOD_NS

    async def _run_inputs(self, reader):
        last_tick = self._clock.tick
        eligible_ns = 0
        while True:
            last_tick = await self._clock.wait_until_tick(last_tick + 1)
            deadline_ns = self._clock.deadline_ns
            if (self._changing_dimension or self._respawn_pending or deadline_ns < eligible_ns
                    or (self._owned_dry is not None and not self._owned_dry.allows_ordinary_input())
                    or (not self._updated.is_set() and self._boat_input is None)):
                continue
            waited_for_action = self._action_lock.locked()
            async with self._action_lock:
                # The reader's cancellation callback may still be waiting to run.
                if self._closing or (reader is not None and reader.cancelled()):
                    return
                if (self._changing_dimension or self._respawn_pending
                        or (self._owned_dry is not None and not self._owned_dry.allows_ordinary_input())
                        or (self._active_boat() is None and not self._updated.is_set())):
                    continue
                eligible_ns = _skip_expired_input_slots(deadline_ns, perf_counter_ns())
                if eligible_ns != deadline_ns:
                    continue
                try:
                    if self._input_source is None:
                        hold = (self._unconfirmed_ground_release_tick is not None
                                and "jump" not in self._held_controls and not any(self._manual_directions() or ()))
                        if hold:
                            tick = await self._send_input(False, hold_position=True)
                        else:
                            tick = await self._send_input(
                                False, manual_input=True, jump_edge=not self._jump_was_pressed, idle_fall=True,
                            )
                    else:
                        frame = self._input_source()
                        self._set_facing(0.0, frame.yaw)
                        tick = await self._send_input(frame.distance > 0, supplied=frame)
                    if self._on_input_sent is not None:
                        self._on_input_sent(tick, perf_counter_ns())
                except Exception as error:
                    if self._on_input_clock_failure is None:
                        self._clock.stop(error)
                    else:
                        self._on_input_clock_failure(error)
                    raise
            eligible_ns = _next_input_slot(deadline_ns, perf_counter_ns(), contended=waited_for_action)

    async def wait_for_input_end(self) -> None:
        """Wait for ticker shutdown and propagate failures without taking ownership of the task."""
        ticker = self._ticker
        if ticker is None:
            raise RuntimeError("movement has not started")
        await asyncio.wait((ticker,))
        if not ticker.cancelled():
            ticker.result()

    def _check_pose_control(self) -> None:
        if self._closing:
            raise ConnectionError("movement is closed")
        if self._input_source is not None:
            raise RuntimeError("the scheduled input source owns movement")

    async def set_gliding(self, gliding: bool, usable_elytra: Callable[[], bool]) -> int | None:
        # A glide start can wait for a fall without holding the input lock.
        starting = int(bool(gliding))
        self._pending_glide_starts += starting
        try:
            return await self._set_gliding(gliding, usable_elytra)
        finally:
            self._pending_glide_starts -= starting

    async def _set_gliding(self, gliding: bool, usable_elytra: Callable[[], bool]) -> int | None:
        b = self.packets.protocol.binding
        flag = b.ActorFlags.GLIDING
        generation = self._pose_generation
        self._check_pose_control()
        if gliding:
            self._require_prediction()
        if gliding and self._fall_velocity is None:
            async with self._action_lock:
                self._check_pose_control()
                if (generation != self._pose_generation or self._respawn_pending or self._changing_dimension
                        or not self._want_pose_change(flag, True)
                        or not usable_elytra() or self._incompatible_pose()):
                    return None
        if gliding and self._fall_velocity is None:
            interruptions = (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.RespawnPacket.ID)
            try:
                await self.packets.wait_for_packet(
                    (b.CorrectPlayerMovePredictionPacket.ID, *interruptions), timeout=1,
                    match=lambda _: generation != self._pose_generation or self._fall_velocity is not None,
                )
            except TimeoutError:
                return None
        async with self._action_lock:
            self._check_pose_control()
            if gliding:
                self._require_prediction()
            if (generation != self._pose_generation or not self._can_send_input
                    or not self._ray_pose_current or self._boat_input is not None
                    or not self._want_pose_change(flag, gliding)):
                return None
            if gliding:
                if (self._fall_velocity is None or self._observed_ground is not False or self._jump_was_pressed
                        or not usable_elytra() or self._incompatible_pose()):
                    return None
            return await self._send_pose(flag, gliding, generation)

    async def set_crawling(self, crawling: bool, blocks) -> int | None:
        flag = self.packets.protocol.binding.ActorFlags.CRAWLING
        generation = self._pose_generation
        async with self._action_lock:
            self._check_pose_control()
            if crawling:
                self._require_prediction()
            if (generation != self._pose_generation or not self._can_send_input
                    or not self._ray_pose_current or self._boat_input is not None
                    or not self._want_pose_change(flag, crawling) or self._incompatible_pose()):
                return None
            x, y, z = self._input_position
            x, y, z = math.floor(x), math.floor(y - 1.62 + 0.001), math.floor(z)
            head = (x, y + 1, z)
            suitable_headroom = blocks._has_full_collision(head) if crawling else blocks._stance_clearance(head) is True
            if (self._observed_ground is not True or blocks._stance_support((x, y - 1, z)) is not True
                    or blocks._stance_clearance((x, y, z)) is not True or not suitable_headroom):
                return None
            return await self._send_pose(flag, crawling, generation)

    async def set_sneaking(self, sneaking: bool) -> int:
        """Submit a held sneak/stand state; return the submitted client tick.

        This does not imply that BDS accepted the state. Subsequent input
        frames keep the same held state until another call changes it.
        """
        async with self._action_lock:
            if sneaking:
                self._require_prediction()
            if self._input_position is None:
                await self.wait_for_position_sync()
            return await self._submit_control_state("sneak", sneaking)

    async def set_sprinting(self, sprinting: bool) -> int:
        """Hold or release sprint input for subsequent forward-moving frames.

        Sprinting begins only with forward movement and ends when movement stops
        or sneaking starts. Return the submitted tick, not BDS acceptance.
        """
        async with self._action_lock:
            if sprinting:
                self._require_prediction()
            if self._input_position is None:
                await self.wait_for_position_sync()
            return await self._submit_control_state("sprint", sprinting)

    def _clear_swimming(self) -> None:
        self._swim_epoch += 1
        self._swim_submitted = None
        self._swimming = None
        self._swim_metadata_tick = 0
        self._water_swim_tick = None

    async def set_swimming(
        self, swimming: bool, *, water_contact: Callable[[tuple[float, float, float]], bool | None],
        mounted: Callable[[], bool],
    ) -> int | None:
        epoch = self._swim_epoch
        async with self._action_lock:
            if swimming:
                self._require_prediction()
            if self._closing:
                raise ConnectionError("movement is closed")
            if self._input_position is None and not self._respawn_pending:
                await self.wait_for_position_sync()
            if epoch != self._swim_epoch:
                raise RuntimeError("player position changed before submitting swim input")
            if self._respawn_pending:
                return None
            if self._input_source is not None or mounted():
                raise RuntimeError("another input source owns movement")
            if self._swim_submitted is None:
                if bool(self._swimming) == swimming:
                    return None
            else:
                tick, submitted = self._swim_submitted
                # An older or untimed flag can still be observed independently.
                if submitted == swimming and (self._swim_metadata_tick < tick or self._swimming == swimming):
                    return None
            if swimming:
                if (not self._ray_pose_current or not all(map(math.isfinite, self._input_position))
                        or water_contact(self._input_position) is not True):
                    return None

            return await self._submit_swim(swimming, manual_input=True)

    async def _submit_swim(self, swimming, directions=None, *, manual_input=False, constrain_horizontal=None,
                           before_send=None, before_direction_submit=None):
        epoch = self._swim_epoch
        tick = await self._send_input(False, swim_change=swimming, move_vector=directions, manual_input=manual_input,
                                      constrain_horizontal=constrain_horizontal, before_send=before_send,
                                      before_direction_submit=before_direction_submit)
        if epoch == self._swim_epoch:
            self._swim_submitted = (tick, swimming)
        return tick

    def _manual_directions(self, control_update: _ManualControlUpdate | None = None) -> tuple[float, float] | None:
        vector = self._manual_vector if control_update is None else control_update.vector
        target = self._move_target
        if target is None:
            return vector
        x, y, z = self._input_position
        dx, dz = target[0] - x, target[2] - z
        if (self._observed_ground is False or abs(y - 1.62 - target[1]) > 0.05
                or (math.hypot(dx, dz) < 0.01
                    and all(abs(value) < _REST_SPEED for value in self._velocity))):
            self._move_target = None
            return vector
        sneaking = self._sneaking if control_update is None else control_update.sneaking
        return self._ground_target_directions(dx, dz, math.radians(self._rotation[1]), sneaking=sneaking) or vector

    def _ground_target_directions(
        self, dx: float, dz: float, yaw: float, *, sneaking: bool | None = None, ice_cruise: bool = False,
    ) -> tuple[float, float] | None:
        if sneaking is None:
            sneaking = self._sneaking
        scale = 0.3 if sneaking else 1.0
        acceleration = _ICE_ACCELERATION if ice_cruise else self._movement_speed * _GROUND_ACCELERATION * scale
        retention = _ICE_RETENTION if ice_cruise else _GROUND_FRICTION
        if acceleration <= 0:
            return None
        # Steer for the total remaining ground travel, including the coasting
        # distance of the velocity carried into this input.
        ax = (dx * (1 - retention) - self._velocity[0]) / acceleration
        az = (dz * (1 - retention) - self._velocity[2]) / acceleration
        cap = max(1.0, math.hypot(ax, az))
        return ((ax * math.cos(yaw) + az * math.sin(yaw)) / cap,
                (-ax * math.sin(yaw) + az * math.cos(yaw)) / cap)

    def _clear_manual_input(self) -> None:
        self._manual_vector = None
        self._move_target = None
        self._held_controls.difference_update(_DIRECTION_CONTROLS)
        self._held_controls.discard("jump")

    @property
    def manual_move_vector(self) -> tuple[float, float] | None:
        return self._manual_vector

    def get_control_state(self, control: _Control) -> bool:
        if control not in _CONTROLS:
            raise ValueError(f"unknown control: {control!r}")
        return control in self._held_controls

    def _set_held_control(self, control: _Control, pressed: bool) -> None:
        if pressed:
            self._held_controls.add(control)
        else:
            self._held_controls.discard(control)

    async def set_control_state(self, control: _Control, pressed: bool) -> None:
        if control not in _CONTROLS:
            raise ValueError(f"unknown control: {control!r}")
        if not isinstance(pressed, bool):
            raise TypeError("pressed must be boolean")
        async with self._action_lock:
            self._check_pose_control()
            self._require_ground_input()
            if self.get_control_state(control) == pressed:
                return
            if pressed:
                self._require_prediction()
            if control in _DIRECTION_CONTROLS:
                keys = self._held_controls
                self._set_held_control(control, pressed)
                self._move_target = None
                self._manual_vector = (
                    float(("left" in keys) - ("right" in keys)),
                    float(("forward" in keys) - ("back" in keys)),
                )
                return

            if self._input_position is None:
                await self.wait_for_position_sync()
            self._require_ground_input()
            await self._submit_control_state(control, pressed)

    async def _submit_control_state(self, control: _Control, pressed: bool) -> int:
        held = self._held_controls.copy()
        if pressed:
            held.add(control)
        else:
            held.discard(control)
        return await self._send_input(False, control_update=_ManualControlUpdate(
            held, self._manual_vector,
            sneaking=pressed if control == "sneak" else self._sneaking,
            sprint_key=pressed if control == "sprint" else self._sprint_key,
            release_sprint=self._sprint_release_pending,
        ))

    async def clear_control_states(self) -> None:
        async with self._action_lock:
            self._check_pose_control()
            self._require_ground_input()
            if self._held_controls - _DIRECTION_CONTROLS and self._input_position is None:
                await self.wait_for_position_sync()
            held = self._held_controls
            vector = (0.0, 0.0) if self._manual_vector is not None else None
            if not held - _DIRECTION_CONTROLS:
                self._manual_vector = vector
                held.clear()
                return

            self._require_ground_input()
            await self._send_input(False, control_update=_ManualControlUpdate(
                set(), vector,
                sneaking=self._sneaking and "sneak" not in held,
                sprint_key=self._sprint_key and "sprint" not in held,
                release_sprint=self._sprinting if "sprint" in held else self._sprint_release_pending,
            ))

    async def set_move_vector(self, strafe: float, forward: float) -> None:
        """Hold a local direction on scheduled frames, with positive left and forward."""
        if not all(math.isfinite(value) and abs(value) <= 1 for value in (strafe, forward)):
            raise ValueError("strafe and forward must be finite and between -1 and 1")
        async with self._action_lock:
            if self._closing:
                raise ConnectionError("movement is closed")
            if self._input_source is not None:
                raise RuntimeError("the scheduled input source owns movement")
            self._require_ground_input()
            if strafe or forward:
                self._require_prediction()
            self._move_target = None
            self._held_controls.difference_update(_DIRECTION_CONTROLS)
            self._manual_vector = (float(strafe), float(forward))

    async def set_boat_input(self, *, forward: bool, turn: Literal["left", "right"] | None) -> None:
        if not isinstance(forward, bool):
            raise TypeError("boat forward input must be boolean")
        if turn not in (None, "left", "right"):
            raise ValueError("boat turn must be left, right, or None")
        async with self._action_lock:
            if self._closing:
                raise ConnectionError("movement is closed")
            if self._input_source is not None:
                raise RuntimeError("the scheduled input source owns movement")
            self._require_prediction()
            boat = self._observed_driver_boat()
            if boat is None:
                raise RuntimeError("boat input requires an observed driver seat")
            directions = (1.0 if turn == "left" else -1.0 if turn == "right" else 0.0, float(forward))
            if self._active_boat() is None:
                self._unsubscribe_boat = self._entities.subscribe_vehicle_links(
                    self._clear_boat_input, rider_entity_id=self._entities._own_entity_id, vehicle_entity_id=None,
                )
                self._clear_manual_input()
                self._velocity = (0.0, 0.0, 0.0)
                self._finish_jump()
                self._pending_landing = None
                self._sprint_jump_extra = (0.0, 0.0)
                self._last_correction_tick = self._tick - 1
                self._boat_input = _BoatInput(boat.entity_id, boat.runtime_id, directions, self._tick - 1)
            else:
                self._boat_input.directions = directions

    async def set_horse_input(
        self, direction: Literal["forward", "backward"] | None, *, strafe: Literal["left", "right"] | None,
    ) -> None:
        if direction not in (None, "forward", "backward"):
            raise ValueError("horse direction must be forward, backward, or None")
        if strafe not in (None, "left", "right"):
            raise ValueError("horse strafe must be left, right, or None")
        async with self._action_lock:
            self._require_input()
            if self._input_source is not None:
                raise RuntimeError("the scheduled input source owns movement")
            horse = self._observed_driver_horse() if self.packets.protocol.number == 2225 else None
            if horse is None:
                self._clear_horse_input()
                raise RuntimeError(
                    "horse input requires the observed driver seat of a saddled adult horse, donkey, or mule"
                )
            if direction is None and strafe is None:
                self._clear_horse_input()
                return
            self._require_prediction()
            directions = (1 if strafe == "left" else -1 if strafe == "right" else 0,
                          1 if direction == "forward" else -1 if direction == "backward" else 0)
            if self._horse_directions() is not None:
                self._horse_input.directions = directions
                return
            stop_metadata = self._entities.subscribe_entity_metadata_updates(
                lambda _update: self._horse_directions(), runtime_id=horse.runtime_id,
            )
            stop_links = self._entities.subscribe_vehicle_links(
                self._clear_horse_input, rider_entity_id=self._entities._own_entity_id, vehicle_entity_id=None,
            )
            stop_lifecycle = self._entities.subscribe_entity_lifecycle(self._on_horse_lifecycle)
            self._clear_manual_input()
            self._horse_input = _HorseInput(horse.entity_id, horse.runtime_id, directions,
                                            (stop_metadata, stop_links, stop_lifecycle))

    async def move_to(self, position: tuple[float, float, float]) -> None:
        """Set a same-level feet target for the scheduled ordinary movement."""
        target = tuple(map(float, position))
        if len(target) != 3 or not all(map(math.isfinite, target)):
            raise ValueError("move_to requires three finite coordinates")
        async with self._action_lock:
            if self._closing:
                raise ConnectionError("movement is closed")
            if self._input_source is not None:
                raise RuntimeError("the scheduled input source owns movement")
            self._require_ground_input()
            self._require_prediction()
            if self._input_position is None:
                await self.wait_for_position_sync()
            x, y, z = self._input_position
            feet_y = y - 1.62
            if self._observed_ground is False or abs(feet_y - target[1]) > 0.05:
                raise ValueError(
                    f"move_to requires a target on the current ground level "
                    f"(feet Y={feet_y}, target Y={target[1]}, on_ground={self._observed_ground})"
                )
            if target != self._move_target:
                dx, dz = target[0] - x, target[2] - z
                if dx or dz:
                    self._set_facing(self._rotation[0], math.degrees(math.atan2(-dx, dz)))
            self._held_controls.difference_update(_DIRECTION_CONTROLS)
            self._manual_vector = (0.0, 0.0)
            self._move_target = target

    async def jump(self) -> int:
        """Submit a one-tick jump press and predicted vertical motion.

        Return the submitted tick, not proof of BDS displacement. The idle
        input stream continues the trajectory and releases the press.
        """
        async with self._action_lock:
            self._require_ground_input()
            self._require_prediction()
            if self._input_position is None:
                await self.wait_for_position_sync()
            return await self._send_input(False, jump_pressed=True, manual_input=True, track_stationary_jump=True)

    async def set_flying(self, flying: bool, state: PlayerState, *, require_permission: bool = True) -> None:
        """Submit the jump-key double tap or return if the current target matches.

        The server decides whether the switch takes effect.
        """
        self._require_prediction()
        authorization_revision = state.flight_authorization_revision

        def require_same_authorization():
            if authorization_revision != state.flight_authorization_revision:
                raise PermissionError("flight authorization changed during flight switch")

        def before_send():
            require_same_authorization()
            state.flight_target(require_permission=require_permission)

        if require_permission:
            state.flight_target(require_permission=True)
        async with self._action_lock:
            self._require_prediction()
            require_same_authorization()
            await self._switch_flight(flying, state, require_permission, before_send, require_same_authorization)

    async def _switch_flight(self, flying, state, require_permission, before_send, check_authorization,
                             *, validate_step=None):
        target, _ = state.flight_target(require_permission=require_permission)
        if target == flying:
            return
        if self._input_position is None:
            await self.wait_for_position_sync()
        for pressed, switch in ((True, None), (False, None), (True, flying)):
            check_authorization()
            target, revision = state.flight_target(require_permission=require_permission)
            if target == flying:
                return
            tick = await self._send_input(False, jump_pressed=pressed, flight_switch=switch,
                                          move_vector=self._manual_directions(), before_send=before_send,
                                          validate_step=validate_step, _flight_toggle=True)
            # An input already in the transport can finish after authorization changes.
            check_authorization()
            if switch is None:
                await self._clock.wait_ticks(1)
        state.flight_submitted(flying, revision)
        self._flight_start_tick = tick if flying else None

    def _flight_directions(self, dx, dz, tolerance, yaw):
        vx, _, vz = self._velocity
        coast = (vx / _FLIGHT_HORIZONTAL_BRAKE, vz / _FLIGHT_HORIZONTAL_BRAKE)
        if math.hypot(dx - coast[0], dz - coast[1]) <= tolerance / 2:
            return 0.0, 0.0
        # Choose the impulse that would stop on the target if the next input
        # were neutral. Large errors use the full directional input.
        travel = 1 + _FLIGHT_AIR_DRAG / _FLIGHT_HORIZONTAL_BRAKE
        ax, az = dx / travel - vx, dz / travel - vz
        limit = max(_FLIGHT_HORIZONTAL_ACCELERATION, math.hypot(ax, az))
        sine, cosine = math.sin(yaw), math.cos(yaw)
        strafe = (ax * cosine + az * sine) / limit
        forward = (-ax * sine + az * cosine) / limit
        return (strafe if abs(strafe) > 0.01 else 0.0,
                forward if abs(forward) > 0.01 else 0.0)

    def _flight_input(self, dx, dy, dz, horizontal_tolerance, vertical_tolerance):
        yaw = math.radians(self._rotation[1])
        vector = self._flight_directions(dx, dz, horizontal_tolerance, yaw)
        neutral = _FlightInput(vector, 0, yaw)

        def vertical_error(frame):
            delta, velocity = frame.step(self._velocity)
            return abs(dy - delta[1] - velocity[1] * _FLIGHT_IDLE_DAMPING / _FLIGHT_VERTICAL_BRAKE)

        if vertical_error(neutral) <= vertical_tolerance / 2:
            return neutral
        release_tick = self._jump_release_clock_tick
        may_press = (self._jump_was_pressed or release_tick is None
                     or self._clock.tick - release_tick >= _FLIGHT_JUMP_RELEASE_TICKS)
        choices = (neutral, _FlightInput(vector, -1, yaw))
        if may_press:
            choices += (_FlightInput(vector, 1, yaw),)
        return min(choices, key=vertical_error)

    def _flight_braking_clearance(self, blocks, feet, command):
        # After this command the action may have to release both axes. Check
        # the submitted step and the remaining coast before pressing a key.
        neutral = _FlightInput()
        velocity = self._velocity
        known = True
        for frame in (command,) + (neutral,) * _FLIGHT_BRAKING_TICKS:
            delta, velocity = frame.step(velocity)
            next_feet = tuple(a + b for a, b in zip(feet, delta))
            clear = blocks._flight_clearance(feet, next_feet)
            if clear is False:
                return False
            known = known and clear is True
            feet = next_feet
            if math.hypot(*velocity) < 0.0001:
                break
        return True if known else None

    async def fly_to(self, blocks, state: PlayerState, feet_position, *,
                     horizontal_tolerance: float, vertical_tolerance: float, ticks: int) -> FlightResult:
        target = tuple(map(float, feet_position))
        if len(target) != 3 or not all(map(math.isfinite, target)):
            raise ValueError("fly_to requires three finite feet coordinates")
        if not all(math.isfinite(value) and value > 0 for value in (horizontal_tolerance, vertical_tolerance)):
            raise ValueError("flight tolerances must be finite and positive")
        if type(ticks) is not int or ticks <= 0:
            raise ValueError("flight ticks must be a positive integer")
        self._check_pose_control()
        self._require_prediction()
        state.flight_target(require_permission=True)
        if not state._flight_in_creative:
            raise PermissionError("fly_to requires ordinary Creative mode")
        authorization = state.flight_authorization_revision
        generation = self._pose_generation
        async with self._action_lock:
            self._check_pose_control()
            if generation != self._pose_generation or authorization != state.flight_authorization_revision:
                return FlightResult("stopped", 0, self.state.feet_position)
            self._require_ground_input()
            self._require_prediction()
            flags = self.packets.protocol.binding.ActorFlags

            def incompatible_pose():
                return (self._incompatible_pose() or self._actor_flag(flags.GLIDING)
                        or self._actor_flag(flags.CRAWLING))

            if self._sneaking or self._sprint_key or incompatible_pose():
                raise RuntimeError("fly_to requires the ordinary standing controls")
            first_tick = self._tick
            deadline = self._clock.get_tick() + ticks
            teleport = self._teleport_pending
            self._stop_requested = False
            done = self._active_done = asyncio.Event()
            status = None
            cruising = False

            def check_authorization():
                if generation != self._pose_generation or authorization != state.flight_authorization_revision:
                    raise _FlightInterrupted("stopped")

            def guard():
                if self._closing:
                    raise ConnectionError("movement closed during flight")
                check_authorization()
                if (self._stop_requested or self._changing_dimension
                        or self._teleport_pending not in (None, teleport)
                        or not state._flight_in_creative
                        or incompatible_pose()
                        or (self._entities is not None and self._entities.vehicle() is not None)):
                    raise _FlightInterrupted("stopped")
                if self._clock.get_tick() >= deadline:
                    raise _FlightInterrupted("budget")

            def current_feet():
                feet = self.state.feet_position
                if feet is None or not all(map(math.isfinite, feet)):
                    raise _FlightInterrupted("unknown")
                return feet

            def require_clearance(start, end):
                clear = blocks._flight_clearance(start, end)
                if clear is not True:
                    raise _FlightInterrupted("blocked" if clear is False else "unknown")

            def validate_takeoff_step(origin, next_pos):
                x, y, z = origin
                nx, ny, nz = next_pos
                require_clearance((x, y - 1.62, z), (nx, ny - 1.62, nz))

            try:
                guard()
                feet = current_feet()
                flying, _ = state.flight_target(require_permission=True)
                takeoff_height = feet[1] + _FLIGHT_TAKEOFF_CLEARANCE

                def guard_takeoff():
                    guard()
                    x, y, z = current_feet()
                    require_clearance((x, y, z), (x, max(y, takeoff_height), z))

                if flying:
                    require_clearance(feet, feet)
                else:
                    guard_takeoff()
                self._clear_manual_input()
                if not flying:
                    # Release a previous jump press before a new double tap.
                    if self._jump_was_pressed:
                        await self._send_input(False, before_send=guard_takeoff, validate_step=validate_takeoff_step)
                        await self._clock.wait_ticks(1)
                    await self._switch_flight(True, state, True, guard_takeoff, check_authorization,
                                              validate_step=validate_takeoff_step)
                    await self._clock.wait_ticks(1)
                while state._observed_flying is not True:
                    guard()
                    if state.flight_target(require_permission=True)[0] is not True:
                        raise _FlightInterrupted("stopped")
                    start_tick = self._flight_start_tick
                    if start_tick is None:
                        raise _FlightInterrupted("unknown")
                    grounding = self._server_grounding
                    if (grounding is not None and grounding[0] >= start_tick + _FLIGHT_TAKEOFF_OBSERVATION
                            and grounding[1] is False and abs(grounding[3][1]) < _REST_SPEED):
                        break
                    await self._send_input(False, before_send=guard, validate_step=validate_takeoff_step)
                    await self._clock.wait_ticks(1)
                self._finish_jump()
                self._sprint_jump_extra = (0.0, 0.0)
                cruising = True
                status = await self._fly_towards(blocks, state, target, horizontal_tolerance, vertical_tolerance, guard)
            except _FlightInterrupted as interruption:
                status = interruption.args[0]
            finally:
                try:
                    if self._tick > first_tick and status != "predicted_arrived":
                        sneak_changed = self._sneaking
                        self._sneaking = False
                        if self._can_send_input and generation == self._pose_generation:
                            self._finish_jump()
                            self._sprint_jump_extra = (0.0, 0.0)
                            release = None
                            feet = self.state.feet_position
                            if cruising and all(map(math.isfinite, (*feet, *self._velocity))):
                                neutral = _FlightInput()
                                if self._flight_braking_clearance(blocks, feet, neutral) is True:
                                    release = neutral
                            # A cancelled send may have put a jump press on the
                            # wire before its local key state could be committed.
                            if status is None:
                                self._jump_was_pressed = True
                            try:
                                await self._send_input(False, sneak_changed=sneak_changed, flight=release)
                            except Exception:
                                if status is not None:
                                    raise
                        else:
                            self._jump_was_pressed = False
                finally:
                    self._active_done = None
                    done.set()
            return FlightResult(status, self._tick - first_tick, self.state.feet_position)

    async def _fly_towards(self, blocks, state, target, horizontal_tolerance, vertical_tolerance, guard):
        correction = self._last_correction_tick
        history: dict[int, _FlightInput] = {}
        generation = self._pose_generation
        position_current = True
        hover_at = None
        settled = 0

        def replay_correction():
            nonlocal correction, history
            if correction == self._last_correction_tick:
                return True
            observed = self._server_grounding
            if (observed is None or observed[0] != self._last_correction_tick
                    or generation != self._pose_generation or not self._can_send_input):
                return False
            correction, on_ground, origin, velocity = observed
            if self.position is not origin:
                # A later authoritative position already replaced this correction.
                history.clear()
                return True
            history = {tick: frame for tick, frame in history.items() if tick > correction}
            if on_ground:
                return True
            # Advance only through inputs successfully sent after the corrected tick.
            for frame in history.values():
                delta, velocity = frame.step(velocity)
                origin = tuple(a + b for a, b in zip(origin, delta))
            self._input_position, self._velocity = origin, velocity
            return True

        while True:
            guard()
            if state.flight_target(require_permission=True)[0] is not True or self._observed_ground is True:
                return "stopped"
            if not position_current:
                return "unknown"
            feet = self.state.feet_position
            if feet is None or not all(map(math.isfinite, (*feet, *self._velocity))):
                return "unknown"
            dx, dy, dz = (goal - current for goal, current in zip(target, feet))
            frame = self._flight_input(dx, dy, dz, horizontal_tolerance, vertical_tolerance)
            clear = self._flight_braking_clearance(blocks, feet, frame)
            if clear is not True:
                return "blocked" if clear is False else "unknown"
            vx, vy, vz = self._velocity
            coast = (vx / _FLIGHT_HORIZONTAL_BRAKE, vy * _FLIGHT_IDLE_DAMPING / _FLIGHT_VERTICAL_BRAKE,
                     vz / _FLIGHT_HORIZONTAL_BRAKE)
            at_rest = (not (any(frame.vector) or frame.vertical or self._jump_was_pressed or self._sneaking)
                       and math.hypot(*coast) <= _FLIGHT_HOVER_DRIFT
                       and math.hypot(dx, dz) <= horizontal_tolerance and abs(dy) <= vertical_tolerance
                       and math.hypot(dx - coast[0], dz - coast[2]) <= horizontal_tolerance
                       and abs(dy - coast[1]) <= vertical_tolerance)
            if not at_rest:
                hover_at = None
                settled = 0
            elif hover_at is None or math.dist(hover_at, feet) > _FLIGHT_HOVER_DRIFT:
                hover_at = feet
                settled = 0
            elif settled >= _FLIGHT_HOVER_TICKS:
                return "predicted_arrived"
            descending = frame.vertical < 0
            sneak_changed = descending != self._sneaking
            self._sneaking = descending
            try:
                tick = await self._send_input(False, flight=frame, sneak_changed=sneak_changed, before_send=guard)
                history[tick] = frame
                if at_rest:
                    settled += 1
                await self._clock.wait_ticks(1)
            finally:
                # A timed-out or stopped action releases from the current prediction.
                position_current = replay_correction()

    async def missed_swing(self) -> int:
        """Left-click air: send the attack swing, then one MISSED_SWING input frame.

        Return the submitted client tick, not server acceptance.
        """
        async with self._action_lock:
            if self._input_position is None:
                await self.wait_for_position_sync()
            b = self.packets.protocol.binding
            await self.packets.send(animation(b, self.player_id, "SWING", source="ATTACK"))
            return await self._send_input(False, missed_swing=True, manual_input=True)

    async def stop_moving(self) -> None:
        """Release held directions and wait for an active action's release frames."""
        self._clear_horse_input()
        if self._boat_input is not None:
            self._boat_input.directions = (0.0, 0.0)
        done = self._active_done
        if done is not None:
            self._stop_requested = True
            if self._parkour_control is not None and not self._parkour_control.expired():
                self._parkour_control.reschedule(asyncio.get_running_loop().time())
            if self._navigation_pose is not None:
                self._navigation_pose.cancel()
            self._cancel_navigation_edit()
            if self._navigation_wake is not None:
                self._navigation_wake.set()
            await done.wait()
        elif self._manual_vector is not None:
            async with self._action_lock:
                if self._manual_vector is not None:
                    self._move_target = None
                    self._held_controls.difference_update(_DIRECTION_CONTROLS)
                    self._manual_vector = (0.0, 0.0)

    def _cancel_navigation_edit(self) -> None:
        if self._navigation_edit is not None and not self._navigation_edit.cancelling():
            self._navigation_edit.cancel()

    async def walk_forward(self, ticks: int = 24) -> int:
        """Submit forward input at 20 Hz, then release it. Return submitted moving frames."""
        return await self._walk(ticks, forward=True)

    async def walk_backward(self, ticks: int = 24) -> int:
        """Submit backward input at 20 Hz without turning; return submitted frames."""
        return await self._walk(ticks, backward=True)

    async def strafe_left(self, ticks: int = 24) -> int:
        """Submit leftward input without turning; return submitted frames."""
        return await self._walk(ticks, strafe=1)

    async def strafe_right(self, ticks: int = 24) -> int:
        """Submit rightward input without turning; return submitted frames."""
        return await self._walk(ticks, strafe=-1)

    async def walk_forward_left(self, ticks: int = 24) -> int:
        """Submit simultaneous forward/left input; return submitted frames."""
        return await self._walk(ticks, forward=True, strafe=1)

    async def walk_forward_right(self, ticks: int = 24) -> int:
        """Submit simultaneous forward/right input; return submitted frames."""
        return await self._walk(ticks, forward=True, strafe=-1)

    async def walk_backward_left(self, ticks: int = 24) -> int:
        """Submit simultaneous backward/left input; return submitted frames."""
        return await self._walk(ticks, backward=True, strafe=1)

    async def walk_backward_right(self, ticks: int = 24) -> int:
        """Submit simultaneous backward/right input; return submitted frames."""
        return await self._walk(ticks, backward=True, strafe=-1)

    async def jump_forward(self, ticks: int = 24) -> int:
        """Jump once while walking forward, then release forward input."""
        return await self._walk(ticks, forward=True, jump_first=True)

    async def sprint_jump_forward(self, runup_ticks: int = 8, ticks: int = 24) -> int:
        """Sprint forward for a run-up, jump, and keep carrying forward.

        One input window keeps the sprint key and forward momentum across the
        launch. Position the start so the takeoff frame lands where needed.
        Return submitted moving frames, not a server-observed landing.
        """
        if not isinstance(runup_ticks, int) or isinstance(runup_ticks, bool) or runup_ticks < 0:
            raise ValueError("runup_ticks must be a nonnegative integer")
        if not isinstance(ticks, int) or isinstance(ticks, bool) or ticks <= runup_ticks:
            raise ValueError("ticks must be an integer greater than runup_ticks")
        await self.set_sprinting(True)
        try:
            return await self._walk(ticks, forward=True, jump_at=runup_ticks)
        finally:
            await self.set_sprinting(False)

    async def hop_forward(self, ticks: int = 32) -> int:
        """Keep walking forward and jump again whenever the predicted player lands.

        Suitable for a prepared level floor; return submitted moving frames,
        not a server-observed landing or number of accepted jumps.
        """
        return await self._walk(ticks, forward=True, repeat_jump=True)

    async def hop_backward(self, ticks: int = 32) -> int:
        """Keep moving backward and jump again after predicted landings.

        Suitable for level ground; return submitted moving frames, not
        server-confirmed jumps or displacement.
        """
        return await self._walk(ticks, backward=True, repeat_jump=True)

    async def hop_left(self, ticks: int = 32) -> int:
        """Keep strafing left and repeat jumps after predicted landings.

        Suitable for prepared level ground; return submitted moving frames.
        """
        return await self._walk(ticks, strafe=1, repeat_jump=True)

    async def hop_right(self, ticks: int = 32) -> int:
        """Keep strafing right and repeat jumps after predicted landings.

        Suitable for prepared level ground; return submitted moving frames.
        """
        return await self._walk(ticks, strafe=-1, repeat_jump=True)

    async def hop_forward_left(self, ticks: int = 32) -> int:
        """Repeat forward-left jumps after predicted landings on level ground."""
        return await self._walk(ticks, forward=True, strafe=1, repeat_jump=True)

    async def hop_forward_right(self, ticks: int = 32) -> int:
        """Repeat forward-right jumps after predicted landings on level ground."""
        return await self._walk(ticks, forward=True, strafe=-1, repeat_jump=True)

    async def hop_backward_left(self, ticks: int = 32) -> int:
        """Repeat backward-left jumps after predicted landings on level ground."""
        return await self._walk(ticks, backward=True, strafe=1, repeat_jump=True)

    async def hop_backward_right(self, ticks: int = 32) -> int:
        """Repeat backward-right jumps after predicted landings on level ground."""
        return await self._walk(ticks, backward=True, strafe=-1, repeat_jump=True)

    async def jump_backward(self, ticks: int = 24) -> int:
        """Jump once while walking backward, then release backward input."""
        return await self._walk(ticks, backward=True, jump_first=True)

    async def jump_forward_left(self, ticks: int = 24) -> int:
        """Jump once with forward/left input; return submitted moving frames."""
        return await self._walk(ticks, forward=True, strafe=1, jump_first=True)

    async def jump_forward_right(self, ticks: int = 24) -> int:
        """Jump once with forward/right input; return submitted moving frames."""
        return await self._walk(ticks, forward=True, strafe=-1, jump_first=True)

    async def jump_backward_left(self, ticks: int = 24) -> int:
        """Jump once with backward/left input; return submitted moving frames."""
        return await self._walk(ticks, backward=True, strafe=1, jump_first=True)

    async def jump_backward_right(self, ticks: int = 24) -> int:
        """Jump once with backward/right input; return submitted moving frames."""
        return await self._walk(ticks, backward=True, strafe=-1, jump_first=True)

    async def jump_left(self, ticks: int = 24) -> int:
        """Jump once while strafing left, then release lateral input."""
        return await self._walk(ticks, strafe=1, jump_first=True)

    async def jump_right(self, ticks: int = 24) -> int:
        """Jump once while strafing right, then release lateral input."""
        return await self._walk(ticks, strafe=-1, jump_first=True)

    async def _walk(self, ticks: int, *, forward: bool = False,
                    backward: bool = False, strafe: int = 0,
                    jump_first: bool = False, repeat_jump: bool = False,
                    jump_at: int | None = None) -> int:
        if jump_at is not None and (
                not isinstance(jump_at, int) or isinstance(jump_at, bool) or not 0 <= jump_at < ticks):
            raise ValueError("jump_at must be an integer frame inside ticks")
        async with self._action_lock:
            if self._closing:
                raise ConnectionError("movement is closed")
            self._require_ground_input()
            self._require_prediction()
            self._clear_manual_input()
            self._stop_requested = False
            done = self._active_done = asyncio.Event()
            submitted = 0
            try:
                if self._input_position is None:
                    await self.wait_for_position_sync()
                for frame in range(ticks):
                    if self._server_disconnected:
                        self._raise_server_disconnected()
                    if self._stop_requested or self._changing_dimension:
                        break
                    await self._send_input(
                        forward, backward=backward, strafe=strafe,
                        jump_pressed=(jump_first and frame == 0)
                        or (jump_at is not None and frame == jump_at) or (
                            repeat_jump and self._jump_floor_y is None
                            and not self._jump_was_pressed
                        ),
                    )
                    submitted += 1
                    await asyncio.sleep(0.05)
                return submitted
            finally:
                try:
                    await self._release_input()
                finally:
                    self._active_done = None
                    done.set()

    def switch_follow_target(self, runtime_id: int) -> None:
        """Use a new runtime ID on the next active follow frame."""
        if self._follow_target_id is None or self._stop_requested:
            raise RuntimeError("no active entity follow")
        self._follow_target_id = runtime_id

    async def follow_entity(self, entities, runtime_id: int, *, ticks: int = 80,
                            stop_distance: float = 1.5, _resolve=None,
                            _clearance: Callable[[Point, Point], bool | None] | None = None,
                            _start: Callable[[], bool] | None = None,
                            _direction_start: Callable[[], bool] | None = None,
                            _direction_continue: Callable[[], bool] | None = None,
                            _release_idle: asyncio.Event | None = None) -> int:
        """Track an observed actor for up to ticks frames, releasing input on exit.

        Return submitted moving frames, not a server-confirmed arrival.
        The route is not obstacle-aware; a missing actor ends tracking.
        """
        if not math.isfinite(stop_distance) or stop_distance < 0:
            raise ValueError("stop_distance must be finite and nonnegative")
        resolve = entities.get if _resolve is None else _resolve

        def check_target() -> None:
            if resolve(self._follow_target_id) is None:
                raise _FollowTargetLost

        direction_started = False

        def submit_direction() -> None:
            nonlocal direction_started
            if _direction_continue is not None and not _direction_continue():
                raise _FollowTargetLost
            if not direction_started:
                if _direction_start is not None and not _direction_start():
                    raise _FollowTargetLost
                direction_started = True

        guard = submit_direction if _direction_start is not None or _direction_continue is not None else None

        def validate_step(start: Point, end: Point) -> None:
            feet = (start[0], start[1] - 1.62, start[2])
            next_feet = (end[0], end[1] - 1.62, end[2])
            if _clearance(feet, next_feet) is not True:
                raise _FollowTargetLost

        async with self._action_lock:
            release_epoch = self._dimension_epoch if _release_idle is not None else None
            if ((_direction_start is not None and not _direction_start())
                    or (_direction_continue is not None and not _direction_continue())):
                return 0
            if self._closing:
                raise ConnectionError("movement is closed")
            self._require_ground_input()
            self._require_prediction()
            self._clear_manual_input()
            self._stop_requested = False
            self._follow_target_id = runtime_id
            done = self._active_done = asyncio.Event()
            submitted = 0
            release = _resolve is None or ticks != 0
            try:
                if not release:
                    return 0
                if self._input_position is None:
                    await self.wait_for_position_sync()
                if ((_start is not None and (self._stop_requested or not _start()))
                        or (_direction_start is not None and not _direction_start())
                        or (_direction_continue is not None and not _direction_continue())):
                    release = False
                    return 0
                for _ in range(ticks):
                    if self._server_disconnected:
                        self._raise_server_disconnected()
                    if (self._stop_requested
                            or (_direction_start is not None and not direction_started and not _direction_start())
                            or (_direction_continue is not None and not _direction_continue())):
                        break
                    actor = resolve(self._follow_target_id)
                    if actor is None:
                        break
                    x, y, z = self._input_position
                    dx, dz = actor.position[0] - x, actor.position[2] - z
                    forward = math.hypot(dx, dz) > stop_distance
                    if forward:
                        await self.look_at((actor.position[0], y, actor.position[2]))
                    try:
                        direction = {"before_direction_submit": guard} if guard is not None and forward else {}
                        if _resolve is None:
                            await self._send_input(forward, **direction)
                        else:
                            await self._send_input(
                                forward, before_send=check_target,
                                validate_step=None if _clearance is None else validate_step, **direction,
                            )
                    except _FollowTargetLost:
                        break
                    submitted += forward
                    await asyncio.sleep(0.05)
                return submitted
            finally:
                self._follow_target_id = None
                try:
                    if release:
                        if _release_idle is not None:
                            _release_idle.clear()
                        try:
                            if _release_idle is None:
                                await self._release_input()
                            else:
                                await self._release_input(_expected_epoch=release_epoch)
                        finally:
                            if _release_idle is not None:
                                _release_idle.set()
                finally:
                    self._active_done = None
                    done.set()

    @staticmethod
    def _drop_pickup_clearance(blocks, feet: Point, anchor: Point) -> bool | None:
        if anchor[1] < feet[1]:
            return False
        dx, dz = anchor[0] - feet[0], anchor[2] - feet[2]
        distance = math.hypot(dx, dz)
        # Stop when the anchor is inside the standing player's horizontal footprint.
        scale = 0.0 if distance <= _PLAYER_HALF_WIDTH else 1.0 - _PLAYER_HALF_WIDTH / distance
        return blocks._flight_clearance(feet, (feet[0] + dx * scale, feet[1], feet[2] + dz * scale))

    def _drop_pickup_stance(self, anchor: Point | None) -> Point | None:
        origin = self.input_position
        if anchor is None or origin is None:
            return None
        cell_x, feet_y, cell_z = self._foot_cell(origin)
        if (not self._at_standing_height(feet_y)
                or math.dist((cell_x + 0.5, feet_y, cell_z + 0.5), anchor) > _DROP_PICKUP_RADIUS):
            return None
        return origin[0], feet_y, origin[2]

    async def _navigate_drop(self, blocks, entity_id: int, near_anchor: Callable[[], Point | None],
                             rules: NavigationRules, ticks: int, *, deadline: float | None,
                             on_plan: Callable[[NavigationPlan], None] | None = None) -> NavigationResult:
        return await self._navigate_goal(
            blocks, EntityNearGoal(entity_id, _DROP_PICKUP_RADIUS), rules, ticks, deadline=deadline,
            near_anchor=near_anchor, near_clearance=partial(self._drop_pickup_clearance, blocks), on_plan=on_plan,
        )

    async def _approach_drop(self, blocks, entities: Entities, target: EntityState,
                             resolve: Callable[[int], EntityState | None], *, ticks: int,
                             deadline: float | None, search_radius: int | None = None,
                             on_route: Callable[[], None] | None = None,
                             _release_idle: asyncio.Event | None = None) -> None:
        self._require_prediction()
        runtime_id = target.runtime_id
        loop = asyncio.get_running_loop()
        blocked = False
        direct_start_tick = None

        def resolve_in_time(selected: int) -> EntityState | None:
            if not self._stop_requested and (deadline is None or loop.time() < deadline):
                return resolve(selected)
            return None

        def supported_anchor(actor: EntityState | None) -> Point | None:
            anchor = None if actor is None else entities._item_navigation_anchor(actor)
            if anchor is not None:
                x, y, z = map(math.floor, anchor)
                if blocks._stance_support((x, y - 1, z)) is True:
                    return anchor
            return None

        def standing_cell() -> Cell | None:
            origin = self.input_position
            if (origin is None or not all(map(math.isfinite, origin)) or not self._ray_pose_current
                    or not self._navigation_visibility_standing()):
                return None
            cell = self._foot_cell(origin)
            return cell if self._navigation_start_is_standing(blocks, cell) else None

        def direct_is_blocked(step: tuple[Point, Point] | None = None) -> bool:
            if not target.entity_id or (cell := standing_cell()) is None:
                return False
            anchor = supported_anchor(resolve_in_time(runtime_id))
            if anchor is None:
                return False
            x, _, z = self.input_position
            # The swept-cell scan is local even when the caller sets a larger route radius.
            if max(abs(math.floor(anchor[0]) - cell[0]),
                   abs(math.floor(anchor[2]) - cell[2])) > _DROP_DIRECT_PROBE_RADIUS:
                return False
            feet_y = cell[1]
            return (blocks._flight_clearance((x, feet_y, z), (anchor[0], feet_y, anchor[2])) is False
                    or (step is not None and step[0] != step[1] and blocks._flight_clearance(*step) is False))

        def start_direct() -> bool:
            nonlocal blocked, direct_start_tick
            direct_start_tick = self._tick
            blocked = direct_is_blocked()
            return not blocked

        def direct_clearance(start: Point, end: Point) -> bool:
            nonlocal blocked
            # The same drop can move behind a wall after the initial clearance check.
            blocked = direct_is_blocked((start, end))
            return not blocked and (deadline is None or loop.time() < deadline)

        await self.follow_entity(entities, runtime_id, ticks=ticks, stop_distance=0.0,
                                 _resolve=resolve_in_time, _clearance=direct_clearance, _start=start_direct,
                                 _release_idle=_release_idle)
        if not blocked or resolve_in_time(runtime_id) is None:
            return
        assert direct_start_tick is not None
        remaining = ticks - (self._tick - direct_start_tick)
        if remaining <= 0:
            return

        if on_route is not None:
            on_route()
        radius = {} if search_radius is None else {"search_radius": int(search_radius)}
        rules = NavigationRules(**radius, allow_swimming=False, allow_sprinting=False, allow_parkour=False,
                                max_digs=0, max_placements=0)
        route_start_tick = None

        def record_start(_plan: NavigationPlan) -> None:
            nonlocal route_start_tick
            if route_start_tick is None:
                route_start_tick = self._tick

        route = await self._navigate_drop(
            blocks, target.entity_id, lambda: supported_anchor(resolve_in_time(runtime_id)), rules, remaining,
            deadline=deadline, on_plan=record_start,
        )
        if route.status != "reached":
            return
        if route_start_tick is not None:
            remaining -= self._tick - route_start_tick
        if remaining <= 0 or resolve_in_time(runtime_id) is None:
            return

        def resolve_near(selected: int) -> EntityState | None:
            actor = resolve_in_time(selected)
            if actor is None:
                return None
            cell = standing_cell()
            if cell is None or blocks._flat_stance(cell, allow_vegetation=True) is not True:
                return None
            anchor = supported_anchor(actor)
            feet = self._drop_pickup_stance(anchor)
            return actor if feet is not None and self._drop_pickup_clearance(blocks, feet, anchor) is True else None

        await self.follow_entity(entities, runtime_id, ticks=remaining, stop_distance=_PLAYER_HALF_WIDTH,
                                 _resolve=resolve_near, _clearance=blocks._flight_clearance, _release_idle=_release_idle)


    @staticmethod
    def _foot_cell(position: tuple[float, float, float]) -> Cell:
        x, y, z = position
        # Keep a half-block surface in the same cell through float32 position corrections.
        return math.floor(x), round(round(y - 1.62, 4)), math.floor(z)

    def _at_standing_height(self, feet_y: float, *, tolerance: float = 0.05) -> bool:
        return (self._jump_floor_y is None
                and (self._server_grounding is None or self._server_grounding[1])
                and abs(self._input_position[1] - (feet_y + 1.62)) <= tolerance)

    def _current_descent(self) -> _PredictedDescent | None:
        descent = self._predicted_descent
        if descent is None:
            return None
        if not descent.landed and self._pending_landing is not descent.landing:
            if self._landing_candidate is not descent.landing:
                self._predicted_descent = None
            return None
        flags = self.packets.protocol.binding.ActorFlags
        if (descent.blocks.dimension_id != descent.dimension or self._ordinary_prediction_pose() != descent.pose
                or self._teleport_pending is not None or self._jump_floor_y is not None
                or self._incompatible_pose() or self._gliding_or_crawling() or self._swimming
                or self._sneaking or self._actor_flag(flags.SNEAKING) or self._sprint_key or self._sprinting
                or (self._gap_jump_allowed is not None and not self._gap_jump_allowed())):
            self._predicted_descent = None
            return None

        report = self._server_grounding
        if report is not None and report is not descent.correction and report[0] >= descent.landing[0]:
            _, on_ground, position, velocity = report
            eye_y = descent.eye_y
            if (position is not self._input_position or descent.landed
                    or not all(map(math.isfinite, (*position, *velocity)))
                    or (not on_ground and velocity[1] > 0)):
                self._predicted_descent = None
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
                self._predicted_descent = None
                return None
            descent.correction, descent.position, descent.fall_speed = report, position, velocity[1]

        if descent.position is not None and descent.position is not self._input_position:
            self._predicted_descent = None
            return None
        return descent

    def _descent_has_footing(self, blocks, level: int) -> bool:
        descent = self._current_descent()
        if descent is None or not descent.landed or descent.blocks is not blocks or descent.landing[1] != level:
            return False
        if descent.supports(descent.position):
            return True
        self._predicted_descent = None
        return False

    def _walking_height(self, blocks, cell: Cell, grass_path_walking) -> bool:
        if grass_path_walking and blocks._dry_grass_path_stance(cell) is True:
            # Stock BDS reports either grounded Y on a dry path. Do not modify
            # the input origin or accept this lower height on ordinary blocks.
            return (grass_path_walking() and self._observed_ground is True
                    and (self._at_standing_height(cell[1], tolerance=0.001)
                         or self._at_standing_height(cell[1] - 1 / 16, tolerance=0.001)))
        return self._at_standing_height(cell[1])

    def _navigation_start_is_standing(self, blocks, cell: Cell, grass_path_walking=None, *, carpet=False) -> bool:
        if grass_path_walking is not None and not carpet and self._descent_has_footing(blocks, cell[1]):
            return True
        if carpet:
            if (blocks._carpet_walk_stance(cell) is not True or self._observed_ground is not True
                    or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
                return False
        elif not self._walking_height(blocks, cell, grass_path_walking):
            return False
        if self._pending_landing is None:
            return True
        ground_tick = self._ground_correction_tick
        return (ground_tick is not None and ground_tick >= self._pending_landing[0]
                and self._input_position == self.position
                and blocks._flat_stance(cell, allow_vegetation=True) is True)

    def _carpet_overlap(self, graph: _StandingGraph, cell: Cell, *, predicted=False) -> tuple[Cell, Cell] | None:
        blocks = graph.blocks
        if (not graph.carpet_walking or not (self._observed_ground is True or predicted)
                or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)
                or not self._standard_ground_motion(blocks)):
            return None
        x, _, z = self._input_position
        neighbors = _walking_footprint(cell[1], x, z) - {cell}
        if len(neighbors) != 1:
            return None
        neighbor, = neighbors
        if ((blocks._walking_carpet(cell) or blocks._walking_carpet(neighbor))
                and not (graph.is_door(cell) or graph.is_door(neighbor)) and graph.edge(cell, neighbor) is True):
            return cell, neighbor
        return None

    def _supported_pressure_carpet_start(self, graph, cell):
        blocks = graph.blocks
        if (not graph.carpet_walking or not graph.pressure_approach(cell) or not blocks._walking_carpet(cell)
                or self._input_position != self.position or max(map(abs, self._velocity)) >= _REST_SPEED
                or self._unreported_ground_pose(blocks) is None
                or not self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
            return False
        x, eye, z = self._input_position
        feet = (x, eye - 1.62, z)
        return blocks._level_walk_clearance(feet, feet) is True

    def _navigation_start_status(self, graph: _StandingGraph, cell: Cell) -> Literal["unknown", "unreachable"] | None:
        if (self._unconfirmed_ground_release_tick is not None
                or (graph.allow_water and self._position_sequence == self._external_motion_position_sequence)):
            return "unknown"
        if graph.rules.step_regions:
            if self._input_position is None:
                return "unknown"
            x, eye_y, z = self._input_position
            if not graph.rules._region_entry((x, eye_y - 1.62, z), cell):
                return "unreachable"
        blocks = graph.blocks
        if graph.grass_path_walking is not None and self._navigation_grounded_move(blocks):
            return None
        carpet = graph.carpet_walking and blocks._walking_carpet(cell)
        if carpet and blocks._carpet_walk_stance(cell) is None:
            return "unknown"
        traversal = self._navigation_traversal_pose(graph, cell)
        if traversal or graph.tread_kind(cell) is not None or self._navigation_offset_tread(graph, cell):
            footing = self._navigation_tread_footing(graph, traversal=traversal)
            return "unknown" if footing is None else "unreachable" if footing is False else None
        grass_path_walking = graph.grass_path_walking
        if grass_path_walking is not None and not carpet and self._idle_contact_at(blocks, cell[1]) is not None:
            return None
        if (self._navigation_start_is_standing(blocks, cell, grass_path_walking, carpet=carpet)
                or carpet and self._supported_pressure_carpet_start(graph, cell)):
            return None
        if self._pending_landing is None and self._carpet_overlap(graph, cell) is not None:
            return None
        if (graph.carpet_walking and self._observed_ground is True
                and self._at_standing_height(cell[1] + 1 / 16, tolerance=.001)):
            x, _, z = self._input_position
            for support in _walking_footprint(cell[1], x, z):
                block = blocks.observed_block(support)
                if (block is None or block.is_air is None or blocks._walking_carpet(support)
                        and blocks._carpet_walk_stance(support) is None):
                    return "unknown"
        if (grass_path_walking is not None and grass_path_walking()
                and self._at_standing_height(cell[1] - 1 / 16, tolerance=.001)):
            if (self._unreported_ground_pose(blocks) is not None
                    and self._settled_unreported_ground_origin()):
                x, eye, z = self._input_position
                footprint = _walking_footprint(cell[1], x, z)
                if all(map(graph.in_bounds, footprint)):
                    # A settled own pose on the lowered path plane has local
                    # support only if every overlapping column proves that
                    # surface and the actual body footprint is dry and clear.
                    # This is not a server grounding report.
                    feet = x, eye - 1.62, z
                    evidence = (*map(blocks._dry_grass_path_stance, footprint),
                                blocks._level_walk_clearance(feet, feet))
                    if False in evidence:
                        return "unreachable"
                    return None if all(evidence) else "unknown"
            if blocks._dry_grass_path_stance(cell) is None:
                return "unknown"
        return "unreachable"

    def _navigation_edge_pose(self, level: int, blocks=None) -> bool:
        if blocks is not None and self._idle_contact_at(blocks, level) is not None:
            return True
        return (self._observed_ground is not False
                and self._pending_landing is None and self._fall_velocity is None
                and not (self._incompatible_pose() or self._gliding_or_crawling() or self._swimming)
                and self._at_standing_height(level, tolerance=_POSE_TOLERANCE))

    def _navigation_shore_pose(self, blocks, level: int):
        if (self._observed_ground is not True or self._teleport_pending is not None
                or self._position_sequence == self._external_motion_position_sequence
                or self._jump_was_pressed or self._jump_floor_y is not None
                or not self._navigation_edge_pose(level) or not self._standard_ground_motion(blocks)):
            return None
        pose = self._ordinary_prediction_pose()
        if pose is not None:
            return pose, self._pose_generation, self._position_sequence, self._correction_count

    def _navigation_walk_stance(self, graph: _StandingGraph, cell: Cell) -> tuple[bool | None, bool]:
        traversal = self._navigation_traversal_pose(graph, cell)
        offset_tread = self._navigation_offset_tread(graph, cell)
        if traversal or offset_tread:
            footing = self._navigation_tread_footing(graph, traversal=traversal)
            return (None if footing is None else footing is not False), offset_tread
        stance = graph.walk_stance(cell)
        x, y, z = self._input_position
        feet = (x, y - 1.62, z)
        if graph.grass_path_walking is not None and graph.blocks._overhangs_water(feet):
            shore_pose = self._navigation_shore_pose(graph.blocks, cell[1])
            return (False if shore_pose is None else graph.blocks._level_walk_clearance(feet, feet, shore=True)), True
        if graph.grass_path_walking is not None and self._idle_contact_at(graph.blocks, cell[1]) is not None:
            return True, stance is not True or math.hypot(cell[0] + .5 - x, cell[2] + .5 - z) > .12
        if stance is True or graph.grass_path_walking is None or not self._navigation_edge_pose(cell[1]):
            return stance, False
        if len(_walking_footprint(cell[1], x, z)) == 1:
            return stance, False
        return graph.blocks._level_walk_clearance(feet, feet), True

    @staticmethod
    def _navigation_entry_path(blocks, origin: Point, destination: Cell, *, shore=False) -> tuple[Point, ...] | Literal[False] | None:
        x, level, z = destination
        feet = (origin[0], origin[1] - 1.62, origin[2])
        stance = blocks._flat_stance(destination, allow_vegetation=True)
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
                status = blocks._level_walk_clearance(start, end, shore=shore)
            if tracking and status is None:
                blocks._record_missing_sections(missing)
            unknown |= status is None
            return status

        if shore and (dry_target := blocks._level_walk_clearance(target, target)) is not True:
            return dry_target
        if clear(feet, target) is True:
            return (target,)

        def via(axis, coordinate):
            aligned = (coordinate, feet[1], feet[2]) if axis == 0 else (feet[0], feet[1], coordinate)
            if aligned == feet or clear(feet, aligned) is not True:
                return None
            # Establish a dry footprint before changing direction. A turn
            # still over the water would depend on canceling lateral drift.
            if shore and blocks._overhangs_water(aligned):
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
            candidates = blocks._level_walk_alignment_offsets(feet, target)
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
        if self._teleport_pending is not None:
            return None
        if idle_contact and self._idle_contact_at(blocks) is not None and max(map(abs, self._velocity)) < _REST_SPEED:
            x, y, z = self._input_position
            return (x, y - 1.62, z), (self._velocity[0], self._velocity[2])
        if (self._pending_landing is not None or self._jump_floor_y is not None or self._fall_velocity is not None
                or self._jump_was_pressed):
            return False
        x, y, z = self._input_position
        if self._observed_ground is not True and not self._descent_has_footing(blocks, self._foot_cell((x, y, z))[1]):
            return self._observed_ground
        return (x, y - 1.62, z), (self._velocity[0], self._velocity[2])

    def _navigation_supported_drop_start(self, blocks, source, destination):
        """A local stationary dry launch witness, only inside owned navigation."""
        if (self._active_done is None or not self._action_lock.locked()
                or self._stop_requested or self._observed_ground is not None
                or source[1] - destination[1] != 1
                or max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) != 1
                or self._input_position is None or self._foot_cell(self._input_position) != source
                or max(map(abs, self._velocity)) >= _REST_SPEED
                or self._velocity[1] != 0.):
            return None
        witness = self._supported_stationary_input(
            blocks, survival=blocks._player_game_type == "SURVIVAL", input_owned=True, navigation_owned=True)
        if witness is None or not self._at_standing_height(source[1], tolerance=.001):
            return None
        return witness[2], (self._velocity[0], self._velocity[2])

    @staticmethod
    def _adjacent_contact_jump(source: Cell, destination: Cell) -> bool:
        return (destination[1] - source[1] in (0, -1)
                and max(abs(destination[0] - source[0]), abs(destination[2] - source[2])) == 1)

    def _navigation_supported_ascent_start(self, blocks, source, destination):
        """Current owned support, not a newly reported server ground bit."""
        if (self._observed_ground is not None or self._input_position is None
                or self._foot_cell(self._input_position) != source
                or destination[1] - source[1] != 1
                or abs(destination[0] - source[0]) + abs(destination[2] - source[2]) != 1
                or self._velocity != (0., 0., 0.)):
            return None
        witness = self._supported_stationary_input(
            blocks, survival=blocks._player_game_type == "SURVIVAL",
            input_owned=True, navigation_owned=True)
        if witness is None:
            return None
        return witness[2], (0., 0.)

    def _proved_axis_ascent_edge(self, graph, source: Cell, destination: Cell, *, supported_ascent=False):
        """Prove one ordinary axis-aligned rise from supported dry settled feet."""
        blocks = graph.blocks
        contact = self._idle_contact_at(blocks, source[1])
        position = self._input_position
        if (position is None or self._foot_cell(position) != source
                or (contact is None and not supported_ascent and (self._observed_ground is not True
                                         or self._unconfirmed_ground_release_tick is not None
                                         or self._position_sequence == self._external_motion_position_sequence
                                         or self._ordinary_prediction_pose() is None
                                         or not self._ray_pose_current))
                or not self._standard_ground_motion(blocks)
                or destination[1] - source[1] != 1
                or abs(destination[0] - source[0]) + abs(destination[2] - source[2]) != 1
                or max(map(abs, self._velocity)) >= _REST_SPEED
                or graph.uses_tread(source, destination) or graph.is_door(destination)
                or self._navigation_ascent_boost(blocks) != 0
                or graph.edge(source, destination, allow_ordinary=False) is not True):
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
                                   stationary_launch=supported_ascent)

    def _navigation_entry_motion(self, graph, origin: Point, source: Cell, destination: Cell):
        blocks = graph.blocks
        shore = blocks._overhangs_water((origin[0], origin[1] - 1.62, origin[2]))
        if shore and (source[1] != destination[1] or self._navigation_shore_pose(blocks, source[1]) is None):
            return False
        path = self._navigation_entry_path(blocks, origin, destination, shore=shore)
        if isinstance(path, tuple) and max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) == 1:
            return _OrdinaryEdge("walk", path=path)
        if shore:
            return None if path is None else False
        contact = self._idle_contact_at(blocks, source[1])
        if contact is not None and destination[1] - source[1] == 1:
            transition = self._proved_axis_ascent_edge(graph, source, destination)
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
        if graph.grass_path_walking is None or self._idle_contact_at(graph.blocks, cell[1]) is None:
            return False
        # Keep exact goal matching for a certified origin already over a grid stance.
        return graph.check_goal(goal, cell, eye=self._input_position,
                                visibility_standing=self._navigation_visibility_standing)[0] is not True

    def _navigation_entry_edge(
        self, graph, origin: Point, source: Cell, destination: Cell, *, offset_tread=False,
    ) -> bool | None:
        if offset_tread:
            if self._input_position != origin or self._idle_contact_at(graph.blocks) is not None:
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
            shore = graph.blocks._overhangs_water(feet)
            if shore and self._navigation_shore_pose(graph.blocks, source[1]) is None:
                return False
            return graph.blocks._level_walk_clearance(feet, feet, shore=shore)
        motion = self._navigation_entry_motion(graph, origin, source, destination)
        return True if isinstance(motion, _OrdinaryEdge) else motion

    def _unreported_ground_pose(self, blocks):
        if (self._observed_ground is not None or self._input_position is None or not self._can_send_input
                or not self._prediction_enabled or not self._ray_pose_current or self._teleport_pending is not None
                or self._jump_floor_y is not None or self._jump_was_pressed or self._pending_landing is not None
                or self._fall_velocity is not None or self._unconfirmed_ground_release_tick is not None
                or self._position_sequence == self._external_motion_position_sequence
                or self._prediction_flying is not None and self._prediction_flying()
                or self._swimming or self._incompatible_pose() or not self._ordinary_ground_controls(blocks)
                or not all(map(math.isfinite, (*self._input_position, *self._velocity, self._movement_speed)))):
            return None
        return self._pose_generation, self._prediction_pose_revision, self._position_sequence, self._correction_count

    def _settled_unreported_ground_origin(self) -> bool:
        observation = self.position_observation
        return (self._input_position == self.position and max(map(abs, self._velocity)) < _REST_SPEED
                # With unreported grounding, MovePlayer can only be an acknowledged teleport.
                and (observation is None or observation.source in ("Respawn", "MovePlayer")))

    def _settled_unreported_descent_origin(self, blocks, source: Cell) -> bool:
        """Prove an accepted stationary origin without inventing a ground report."""
        if (self._stop_requested or self._unreported_ground_pose(blocks) is None
                or not self._settled_unreported_ground_origin()):
            return False
        x, y, z = self._input_position
        feet = x, y - 1.62, z
        return (math.hypot(x - source[0] - .5, z - source[2] - .5) <= .12
                and _walking_footprint(source[1], x, z).issubset({source})
                and self._at_standing_height(source[1], tolerance=.001)
                and blocks._level_walk_clearance(feet, feet) is True)

    def _navigation_tread_footing(self, graph: _StandingGraph, *, predicted=False, traversal=False):
        if ((self._observed_ground is False or self._fall_velocity is not None)
                and self._idle_contact_at(graph.blocks) is None):
            return False
        if (self._jump_floor_y is not None or self._pending_landing is not None
                or not self._standard_ground_motion(graph.blocks)):
            return False
        if self._observed_ground is None and (self._unreported_ground_pose(graph.blocks) is None
                or not predicted and not self._settled_unreported_ground_origin()):
            return False
        x, eye_y, z = self._input_position
        feet = x, eye_y - 1.62, z
        if traversal:
            if self._position_sequence == self._external_motion_position_sequence:
                return False
            return traversal_footing(graph.blocks, feet)
        level = tread_footing(graph.blocks, feet)
        if self._observed_ground is None and level is not False and level is not None:
            feet = (x, level, z)
            contact = graph.blocks._level_walk_clearance(feet, feet)
            if contact is not True:
                return contact
        return level

    def _navigation_traversal_pose(self, graph: _StandingGraph, cell: Cell) -> bool:
        if not graph._fractional_feet:
            return False
        x, eye_y, z = self._input_position
        return graph.traversal_pose(cell, (x, eye_y - 1.62, z))

    def _navigation_offset_tread(self, graph: _StandingGraph, cell: Cell) -> bool:
        x, eye, z = self._input_position
        feet_y = eye - 1.62
        blocks = graph.blocks
        if (abs(feet_y - cell[1]) <= _POSE_TOLERANCE or not graph._fractional_feet
                or self._idle_contact_at(blocks) is not None or graph.tread_kind(cell) is not None
                or graph.traversal_cell(cell) or (graph.carpet_walking and blocks._walking_carpet(cell))
                or blocks._dry_grass_path_stance(cell) is True):
            return False
        if graph.traversal_pose(cell, (x, feet_y, z)):
            return True
        # Missing primary geometry at the fractional contact still needs a footing check.
        return any(
            other != cell and (graph.tread_kind(other) is not None
                               or blocks._stance_air(blocks.observed_block((other[0], math.floor(feet_y), other[2]))) is None)
            for other in _walking_footprint(cell[1], x, z)
        )

    def _is_grounded_move(self, packet, *, after_tick: int) -> bool:
        tick = int(packet.tick)
        return (int(packet.player_id) == self.player_id and int(packet.reset_position) == 0
                and not packet.riding_id and packet.on_ground
                and (tick == 0 or max(after_tick, self._last_correction_tick) < tick < self._tick))

    def _grounded_move_pose(self) -> bool:
        return (self._ordinary_prediction_pose() is not None
                and not (self._incompatible_pose() or self._gliding_or_crawling() or self._swimming))

    def _navigation_grounded_move(self, blocks) -> bool:
        report = self._grounded_move_landing
        grounding = self._server_grounding
        if (report is None or blocks._closed or report is not self._position_observation
                or self._input_position != report.position or self._observed_ground is not True
                or grounding is None or grounding[1] or self._unconfirmed_ground_release_tick is not None
                or not self._grounded_move_pose()):
            return False
        feet = self.observed_feet_position
        return feet is not None and blocks._level_walk_clearance(feet, feet) is True

    def _rebase_grounded_move(self) -> None:
        # The newer normal MovePlayer pose supersedes the older airborne prediction.
        self._grounded_move_landing = None
        self._server_grounding = None
        self._finish_jump()
        self._pending_landing = None
        self._sprint_jump_extra = (0.0, 0.0)

    async def _settle_unexpected_walk_correction(self, blocks, *, frames, current, landing, on_frame):
        """Release a plain walk while the server reports an unexpected airborne pose.

        No movement or jump is predicted here. Require a fresh server grounding
        receipt at or after the release, with the ordinary release proof and
        observed terrain clearance, before letting the caller replan.
        """
        if frames <= 0 or not current():
            return None
        release_tick = self._tick
        self._unconfirmed_ground_release_tick = release_tick
        self._unpredicted_release_tick = release_tick
        for _ in range(frames):
            if not current():
                break
            # Keep the latest accepted pose; this is not a guessed landing.
            on_frame()
            await self._send_input(False, hold_position=True)
            await asyncio.sleep(.05)
            if not current():
                break
            grounding = self._server_grounding
            if (grounding is not None and grounding[0] >= release_tick and grounding[1]
                    and grounding[2] is self.position is self._input_position
                    and self._observed_ground is True and self._unconfirmed_ground_release_tick is None
                    and all(map(math.isfinite, (*grounding[2], *grounding[3])))):
                feet = self.observed_feet_position
                if feet is not None and blocks._level_walk_clearance(feet, feet) is True:
                    return landing(self._foot_cell(self._input_position))
                return None
        return None

    async def _acquire_recovery_stance(self, blocks, mining_epoch: int) -> bool:
        """Acquire the action lock at a standing pose after a routed pickup."""
        after_tick = None
        move_landing = None

        def world_is_current():
            if self._closing:
                raise ConnectionError("movement is closed")
            return blocks._mining_epoch == mining_epoch and not self._changing_dimension

        def landed_by_move():
            return (move_landing is not None and move_landing[0] == self.position
                    and move_landing[1] is self._server_grounding)

        def ready():
            self._require_ground_input()
            position = self._input_position
            if (position is None or not self._can_send_input or not self._ray_pose_current
                    or self._observed_ground is False or not all(map(math.isfinite, position))):
                return False
            cell = self._foot_cell(position)
            if blocks._flat_stance(cell, allow_vegetation=True) is not True:
                return False
            if after_tick is None:
                return self._navigation_start_is_standing(blocks, cell)
            if self.position != position or self.observed_feet_position is None:
                return False
            if landed_by_move():
                return abs(position[1] - (cell[1] + 1.62)) <= 0.05
            # A position-only packet can move the pose onto the floor without
            # establishing that the server says it landed there.
            grounding = self._server_grounding
            return (grounding is not None and grounding[0] > after_tick and grounding[1]
                    and grounding[2] == position and self._navigation_start_is_standing(blocks, cell))

        b = self.packets.protocol.binding

        def observe(raw):
            nonlocal move_landing
            if not world_is_current():
                return True
            if raw.packet_id == b.MovePlayerPacket.ID:
                packet = self.packets.protocol.decode(raw)
                if int(packet.player_id) == self.player_id:
                    landed = self._is_grounded_move(packet, after_tick=after_tick)
                    move_landing = (self.position, self._server_grounding) if landed else None
            return ready()

        observed = (
            b.CorrectPlayerMovePredictionPacket.ID, b.MovePlayerPacket.ID,
            b.ServerPlayerPostMovePositionPacket.ID, b.UpdateBlockPacket.ID,
            b.UpdateSubChunkBlocksPacket.ID, b.LevelChunkPacket.ID, b.SubChunkPacket.ID,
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
                    after_tick = self._last_correction_tick
                await self.packets.wait_for_packet(observed, timeout=None, match=observe)
        return False

    def _navigation_visibility_standing(self) -> bool:
        flags = self.packets.protocol.binding.ActorFlags
        return not (self._observed_ground is False or self._sneaking or self._actor_flag(flags.SNEAKING)
                    or self._swimming or self._incompatible_pose() or self._gliding_or_crawling())

    def _navigation_instances(self, *goals: NavigationGoal | None) -> dict[int | EntityNearGoal, object | None]:
        """Bind visible targets before an action can queue behind other movement."""
        instances: dict[int | EntityNearGoal, object | None] = {}
        entities = self._entities
        if entities is None:
            return instances

        def bind(goal: NavigationGoal | None) -> None:
            if isinstance(goal, EntityNearGoal):
                self._navigation_entity_feet(goal, instances)
                if goal._checks_identity:
                    instances.setdefault(goal, None)
            elif isinstance(goal, EntityVisibilityGoal):
                self._navigation_entity_feet(goal.entity_id, instances)
            elif isinstance(goal, (AnyGoal, AllGoal)):
                for child in goal.goals:
                    bind(child)

        for goal in goals:
            bind(goal)
        if goals and isinstance(primary := goals[0], EntityNearGoal) and primary._checks_identity:
            # The continuous follow lifecycle uses the same bound instance to observe death.
            instances[primary.entity_id] = instances[primary]
        return instances

    def _navigation_entity_feet(
        self, entity: int | EntityNearGoal, instances: dict[int | EntityNearGoal, object | None] | None,
    ) -> Point | None:
        entities = self._entities
        if entities is None:
            return None
        guarded = isinstance(entity, EntityNearGoal) and entity._checks_identity
        entity_id = entity.entity_id if isinstance(entity, EntityNearGoal) else entity
        key = entity if guarded else entity_id
        if instances is not None and key in instances and instances[key] is None:
            return None
        if guarded:
            target = entities._navigation_target(
                entity_id, exclude_dead=True, expected_actor_type=entity.expected_actor_type,
                expected_player_uuid=entity.expected_player_uuid,
            )
        else:
            target = entities._navigation_target(entity_id)
        if target is None:
            return None
        instance, feet = target
        if instances is not None and instances.setdefault(key, instance) is not instance:
            return None
        return feet

    def _navigation_goal(
        self, blocks, goal: NavigationGoal, instances: dict[int | EntityNearGoal, object | None] | None = None, *,
        visibility_budget: _VisibilityScanBudget | None = None, track_terrain=False,
    ):
        if isinstance(goal, EntityNearGoal):
            return _GoalState(goal, point=self._navigation_entity_feet(goal, instances))
        if isinstance(goal, (AllGoal, AnyGoal)):
            children = tuple(self._navigation_goal(blocks, child, instances, visibility_budget=visibility_budget,
                                                   track_terrain=track_terrain) for child in goal.goals)
            return _GoalState(goal, children=children)
        return _resolve_goal(goal, blocks, lambda entity_id: self._navigation_entity_feet(entity_id, instances),
                             visibility_budget, track_terrain=track_terrain)

    def _require_follow_reader(self, failure: Exception | None = None) -> None:
        ended, cause = self.packets._reader_end_result()
        if ended and (failure is None or failure is cause):
            raise ConnectionError("packet stream closed during movement") from cause

    def _ordinary_ground_controls(self, blocks, *, owns_sneak: bool = False) -> bool:
        if (self._gap_jump_allowed is None or blocks._player_game_type != "SURVIVAL"
                or self._input_source is not None or (self._sneaking and not owns_sneak)):
            return False
        return not self._gliding_or_crawling() and self._gap_jump_allowed()

    def _standard_motion(self, blocks, *, owns_sprint: bool = False, owns_sneak: bool = False) -> bool:
        # Stock reports a 0.13 movement attribute while this action sprints.
        speed_is_standard = (math.isclose(self._movement_speed, 0.1, rel_tol=0, abs_tol=1e-6)
                             or (owns_sprint and math.isclose(self._movement_speed, 0.13, rel_tol=0, abs_tol=1e-6)))
        return speed_is_standard and self._ordinary_ground_controls(blocks, owns_sneak=owns_sneak)

    def _standard_ground_motion(self, blocks, *, owns_sneak: bool = False) -> bool:
        return (self._standard_motion(blocks, owns_sneak=owns_sneak)
                and not (self._sprint_key or self._sprinting or self._swimming or self._incompatible_pose()))

    def _capture_stationary_block_input(self, blocks, *, allow_predicted_support=False, input_owned=False,
                                        navigation_owned=False):
        """Capture this owner's eye and a synchronous stationary pose reader.

        The requested action still owns terrain, target, and receipt checks.
        A valid return says nothing about the server receiving an input.
        input_owned is reserved for a synchronous check inside this action's
        already-held input lock, not a caller waiting for that lock.
        """
        eye = self.input_position
        stamp = (self._dimension_epoch, self._pose_generation,
                 self._prediction_pose_revision, self._input_origin_revision)

        def read_current():
            state = self.state
            feet = state.feet_position
            if (not self._can_send_input or self._teleport_pending is not None
                    or self._action_lock.locked() != input_owned
                    or not self._stationary_motion(navigation_owned=navigation_owned)
                    or (state.on_ground is False and not (allow_predicted_support
                                                         and state.predicted_support_contact is True))
                    or not self._standard_ground_motion(blocks)
                    or stamp != (self._dimension_epoch, self._pose_generation,
                                 self._prediction_pose_revision, self._input_origin_revision)
                    or eye is None or not all(map(math.isfinite, eye)) or self.input_position != eye
                    or self.raycast_pose[0] != eye):
                return False, feet
            return True, feet

        return eye, read_current

    def _navigation_speed_stance(self, blocks):
        grounding = self._server_grounding
        eye = self._input_position
        flags = self.packets.protocol.binding.ActorFlags
        if (blocks._protocol != 2225 or blocks._player_game_type != "SURVIVAL"
                or self._input_source is not None or eye is None or eye != self.position
                or self._observed_ground is not True or self._teleport_pending is not None
                or self._pending_landing is not None or self._fall_velocity is not None
                or self._unconfirmed_ground_release_tick is not None
                or self._jump_floor_y is not None or self._jump_was_pressed or any(self._sprint_jump_extra)
                or self._position_sequence == self._external_motion_position_sequence
                or self._position_sequence == self._ground_speed_moved_sequence
                or self._sprint_key or self._sprinting or self._swimming or self._incompatible_pose()
                or self._sneaking or self._gliding_or_crawling()
                or self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM)
                or self._held_controls or self._move_target is not None or any(self._manual_vector or ())):
            return None
        pose = self._ground_speed_pose()
        if pose is None or not all(map(math.isfinite, eye)):
            return None
        rest = (0., 0., 0.)
        if grounding is not None and grounding[2] is self.position and grounding[:2] == (self._ground_correction_tick, True):
            vx, vy, vz = grounding[3]
            if vx or vz or (vy and not math.isclose(vy, -0.0784, abs_tol=1e-6)):
                return None
            if self._velocity not in (grounding[3], rest):
                return None
        else:
            teleport_rest = self._teleport_speed_rest
            if (teleport_rest is None or teleport_rest[0] != self._position_sequence or self._velocity != rest
                    or not self._ground_speed_pose_matches(teleport_rest[1], pose, same_action=False)):
                return None
        feet = (eye[0], eye[1] - 1.62, eye[2])
        if blocks._level_walk_clearance(feet, feet) is not True:
            return None
        return blocks.dimension_id, pose, self._position_sequence, eye

    def _navigation_speed_stance_current(self, request: _NavigationGroundSpeed) -> bool:
        current = self._navigation_speed_stance(request.blocks)
        return (current is not None and current[0] == request.stance[0] and current[2:] == request.stance[2:]
                and self._ground_speed_pose_matches(request.stance[1], current[1]))

    def _navigation_speed_walk_current(self, request: _NavigationGroundSpeed) -> bool:
        return (request.confirmed and self._movement_speed_tick == request.tick
                and self._observed_sprint_speed_at is None and math.isclose(self._movement_speed, .10, abs_tol=1e-6)
                and self._navigation_speed_stance_current(request))

    async def _request_navigation_ground_speed(self, blocks, stance, deadline, *, current):
        loop = asyncio.get_running_loop()
        if deadline is not None and loop.time() >= deadline:
            return "budget"
        previous_wake = self._navigation_wake
        wake = previous_wake or asyncio.Event()
        request = self._navigation_ground_speed = _NavigationGroundSpeed(blocks, stance, self._tick)

        def check():
            if not current() or not self._navigation_speed_stance_current(request):
                raise _NavigationGroundSpeedLost

        with ExitStack() as observers:
            self._navigation_wake = wake
            observers.callback(setattr, self, "_navigation_wake", previous_wake)
            if previous_wake is None:
                observers.callback(self.packets.subscribe_raw(lambda _: wake.set()))
                observers.callback(self.packets.subscribe_reader_end(wake.set))
            limit = loop.time() + _SPRINT_RESET_TIMEOUT
            if deadline is not None:
                limit = min(limit, deadline)
            timeout = asyncio.timeout_at(limit)
            try:
                async with timeout:
                    check()
                    await self._send_input(False, hold_position=True, request_sprint_stop=True,
                                           before_send=check, on_transport_send=lambda _: check())
                    while True:
                        wake.clear()
                        check()
                        if self._navigation_speed_walk_current(request):
                            return None
                        await wake.wait()
            except _NavigationGroundSpeedLost:
                if self._server_disconnected:
                    self._raise_server_disconnected()
                return "stopped" if self._stop_requested else "unknown"
            except TimeoutError:
                if not timeout.expired():
                    raise
                return "budget" if deadline is not None and loop.time() >= deadline else "unknown"

    def _flat_cruise_motion(self, blocks, level: int) -> bool:
        if self._standard_ground_motion(blocks):
            return True
        flags = self.packets.protocol.binding.ActorFlags
        return (self._movement_speed_reported and self._speed_effect_walk_allowed is not None and blocks._protocol == 2225
                and blocks._player_game_type == "SURVIVAL" and self._input_source is None
                and self._observed_ground is True and self._teleport_pending is None
                and self._pending_landing is None and self._at_standing_height(level, tolerance=.001)
                and not (self._sprint_key or self._sprinting or self._swimming or self._sneaking
                         or self._gliding_or_crawling() or self._observed_sprint_speed_at is not None)
                and all(self._actor_flag(flag) is False for flag in (
                    flags.RIDING, flags.SWIMMING, flags.SLEEPING, flags.GLIDING, flags.CRAWLING,
                    flags.SPRINTING, flags.SNEAKING, flags.USINGITEM,
                )) and self._speed_effect_walk_allowed(self._movement_speed))

    def _water_ready(self):
        air = None if self._navigation_air_supply is None else self._navigation_air_supply()
        return air is not None and air >= _WATER_MIN_AIR

    def _navigation_ascent_boost(self, blocks) -> int | None:
        boost = 0 if self._ascent_jump_boost is None else self._ascent_jump_boost()
        if boost and (blocks._player_game_type != "SURVIVAL" or self._input_source is not None
                      or not math.isclose(self._movement_speed, .1, rel_tol=0, abs_tol=1e-6)):
            return None
        return boost

    def _navigation_ascent_start(self, boost: int | None) -> tuple[Point, tuple[float, float]] | None:
        if not boost or self._input_position is None:
            return None
        x, eye_y, z = self._input_position
        return (x, eye_y - 1.62, z), (self._velocity[0], self._velocity[2])

    def _parkour_motion(self, blocks, sprint_start=None) -> bool:
        marker = self._observed_sprint_speed_at
        speed = math.isclose(self._movement_speed, .10, abs_tol=1e-6) or (
            sprint_start is not None and marker is not None and marker[1] == self._pose_generation
            and marker[2] > sprint_start and math.isclose(self._movement_speed, .13, abs_tol=1e-6)
        )
        hunger = None if self._navigation_hunger is None else self._navigation_hunger()
        flags = self.packets.protocol.binding.ActorFlags
        return (blocks._protocol == 2225 and blocks._player_game_type in ("ADVENTURE", "SURVIVAL") and speed
                and hunger is not None and math.isfinite(hunger) and hunger > 6
                and self._gap_jump_allowed is not None and self._gap_jump_allowed()
                and self._input_source is None and not self._sneaking
                and not (self._swimming or self._incompatible_pose() or self._gliding_or_crawling())
                and not (self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM))
                and (sprint_start is not None or not (self._sprint_key or self._sprinting)))

    def _navigation_graph(self, blocks, start, rules, *, legacy=False, ordinary_land=True) -> _StandingGraph:
        calibrated = not legacy and self._standard_ground_motion(blocks)
        surface_walking = ordinary_land and not legacy
        return _StandingGraph(
            blocks, start, rules, allow_vertical=not (self._sprint_key or self._sneaking),
            allow_gap=calibrated, allow_stone_ledge_drop=calibrated, allow_ladder=calibrated,
            allow_lower_slab_lane=calibrated, allow_short_descent=calibrated and surface_walking,
            allow_door=calibrated and surface_walking,
            allow_water=calibrated and rules.allow_swimming and self._water_ready(),
            grass_path_walking=partial(self._standard_ground_motion, blocks) if surface_walking else None,
            carpet_walking=calibrated and surface_walking,
            ascent_jump_boost=self._navigation_ascent_boost(blocks),
            allow_parkour=(not legacy and rules.allow_parkour and rules.allow_sprinting
                           and self._parkour_motion(blocks)),
            parkour_chains=_parkour_candidate_search(blocks),
        )

    def _prepare_navigation_plan(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                                 edit_resources: _EditResources | None = None,
                                 instances=None, expired=None, freeze_placements=False):
        _require_goal(goal)
        if not isinstance(rules, NavigationRules):
            raise TypeError("expected NavigationRules")
        dimension = blocks.dimension_id
        public_rules = rules._bind_dimensions(dimension)
        rules = public_rules._resolve_dimensions(dimension)
        if self._closing:
            raise ConnectionError("movement is closed")
        if not self._can_send_input or not self._ray_pose_current:
            return NavigationPlan(goal, public_rules, dimension, None, "unknown")
        start = self._foot_cell(self._input_position)
        self._require_ground_input()
        if rules.step_regions:
            x, y, z = self._input_position
            if not rules._region_entry((x, y - 1.62, z), start):
                return NavigationPlan(goal, public_rules, dimension, start, "unreachable")
        graph = self._navigation_graph(blocks, start, rules)
        start_status = self._navigation_start_status(graph, start)
        if start_status is not None:
            return NavigationPlan(goal, public_rules, dimension, start, start_status)
        _, edge_pose = self._navigation_walk_stance(graph, start)
        offset_tread = edge_pose and self._navigation_offset_tread(graph, start)
        resources = (edit_resources(rules, None) if edit_resources is not None
                     and (rules.max_digs != 0 or rules.max_placements != 0) else _NO_EDIT_RESOURCES)
        can_dig, place_count, materials = resources.plan_inputs()
        current_goal = self._navigation_goal(blocks, goal, instances,
                                             visibility_budget=_VisibilityScanBudget(rules.max_expansions, expired))
        contact_entry = self._navigation_contact_entry(graph, start, current_goal, edge_pose)
        entry_edge = (partial(self._navigation_entry_edge, graph, self._input_position, start, offset_tread=offset_tread)
                      if contact_entry else None)
        actual_feet = (contact_entry or graph.tread_kind(start) is not None or self._navigation_traversal_pose(graph, start))
        boxes = self._navigation_placement_boxes(blocks) if place_count or materials else ()
        if freeze_placements:
            boxes = tuple(boxes)
        options = dict(
            limit=rules.max_expansions, start_eye=self._input_position if actual_feet else None,
            entry_edge=entry_edge, offset_tread=offset_tread,
            ordinary_start=partial(self._navigation_ordinary_start, blocks),
            ascent_start=self._navigation_ascent_start(graph.ascent_jump_boost),
            start_visibility_standing=self._navigation_visibility_standing,
            dry_flat_stance=partial(_dry_cruise_stance, blocks) if graph.allow_gap else None,
            window_origins=frozenset({start}), can_dig=can_dig, place_count=place_count,
            placement_materials=materials, placement_boxes=boxes,
        )
        return graph, start, current_goal, public_rules, resources, options

    def plan_navigation(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                        edit_resources: _EditResources | None = None) -> NavigationPlan:
        prepared = self._prepare_navigation_plan(blocks, goal, rules, edit_resources=edit_resources)
        if isinstance(prepared, NavigationPlan):
            return prepared
        graph, start, current_goal, public_rules, _, options = prepared
        plan = graph.plan(start, current_goal, **options)
        return plan if graph.rules is public_rules else replace(plan, rules=public_rules)

    async def plan_navigation_async(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                                    edit_resources: _EditResources | None = None,
                                    timeout: float | None = None) -> NavigationPlan:
        """Read-only cooperative search; discard a plan when its evidence changes."""
        _require_goal(goal)
        if timeout is not None and not 0 <= timeout < math.inf:
            raise ValueError("timeout must be finite and nonnegative")
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        def expired():
            return deadline is not None and loop.time() >= deadline

        reads = blocks._new_navigation_terrain_reads()
        instances = self._navigation_instances(goal)
        with blocks._track_navigation_terrain(reads):
            prepared = self._prepare_navigation_plan(
                blocks, goal, rules, edit_resources=edit_resources, instances=instances,
                expired=expired, freeze_placements=True)
        if isinstance(prepared, NavigationPlan):
            return prepared
        graph, start, current_goal, public_rules, resources, options = prepared
        dimension = blocks.dimension_id
        expanded = 0

        def incomplete(status):
            return NavigationPlan(goal, public_rules, dimension, start, status, expanded=expanded)

        def pose_stamp():
            if (self._closing or self._server_disconnected or self._changing_dimension
                    or not self._can_send_input or not self._ray_pose_current
                    or self.packets._reader_end_result()[0]
                    or self._entities is not None and self._entities.vehicle() is not None):
                return None
            ordinary_pose = self._ordinary_prediction_pose()
            standard_ground = self._standard_ground_motion(blocks)
            if not rules.allow_swimming and standard_ground:
                ordinary_pose = self._dry_prediction_pose(ordinary_pose)
            return (blocks.dimension_id, self._dimension_epoch, self._changing_dimension,
                    self._pose_generation, self._input_position, self._velocity, self._observed_ground,
                    self._teleport_pending, ordinary_pose, self._jump_floor_y,
                    self._movement_speed, self._navigation_visibility_standing(), self._action_lock.locked(),
                    self._sprint_key, self._sneaking, standard_ground,
                    self._navigation_ascent_boost(blocks), self._water_ready() if rules.allow_swimming else None,
                    self._parkour_motion(blocks) if rules.allow_parkour and rules.allow_sprinting else None,
                    self._navigation_ordinary_start(blocks), self._unconfirmed_ground_release_tick,
                    self._external_motion_position_sequence, self._awaiting_dismount_pose)

        def resource_stamp(value):
            dig, count, materials = value.plan_inputs()
            return value.snapshot, dig is not None, count, materials

        with blocks._track_navigation_terrain(reads):
            pose = pose_stamp()
        if pose is None:
            return incomplete("unknown")
        points = current_goal.moving_points()
        resource_state = resource_stamp(resources)
        check_resources = edit_resources is not None and (graph.rules.max_digs != 0 or graph.rules.max_placements != 0)
        check_boxes = bool(options["place_count"] or options["placement_materials"])
        slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS
        steps = graph._plan_steps(start, current_goal, **options, expired=expired,
                                  should_pause=lambda: perf_counter_ns() >= slice_end)
        with closing(steps):
            while True:
                if expired():
                    return incomplete("budget")
                try:
                    with blocks._track_navigation_terrain(reads), blocks._cache_navigation_blocks():
                        expanded = next(steps)
                except StopIteration as done:
                    plan = done.value
                    if expired():
                        expanded = plan.expanded
                        return incomplete("budget")
                    return plan if graph.rules is public_rules else replace(plan, rules=public_rules)
                await asyncio.sleep(0)
                if expired():
                    return incomplete("budget")
                with blocks._track_navigation_terrain(reads):
                    if not blocks._navigation_terrain_current(reads) or pose_stamp() != pose:
                        return incomplete("unknown")
                    if points and self._navigation_goal(blocks, goal, instances).moving_points() != points:
                        return incomplete("unknown")
                    if check_resources and resource_stamp(edit_resources(graph.rules, None)) != resource_state:
                        return incomplete("unknown")
                    if check_boxes and tuple(self._navigation_placement_boxes(blocks)) != options["placement_boxes"]:
                        return incomplete("unknown")
                slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS

    def _navigation_placement_boxes(self, blocks: "Blocks", *, unresolved_near: Cell | None = None,
                                    players: bool | None = None, passage_sweep: Box | None = None) -> Iterator[Box]:
        entities = self._entities
        if entities is None:
            return
        binding = self.packets.protocol.binding
        for entity in entities.snapshot():
            if (unresolved_near is not None or players is True) and entity.runtime_id == self.player_id:
                continue
            if players is not None and (entity.actor_type == _PLAYER) != players:
                continue
            view = entities._player_views.get(entity.runtime_id)
            if view is not None and view.game_mode == binding.GameType.SPECTATOR:
                continue
            geometry = entities.observed_entity_geometry(entity.runtime_id, blocks)
            box = None if geometry is None else geometry.bounding_box
            if box is None and geometry is not None and entity.actor_type == _VILLAGER:
                size = geometry.reported_width, geometry.reported_height
                if geometry.pose == "standing" and geometry.reported_scale == 1.0 and size == _VILLAGER_CURSOR_SIZE:
                    # Movement can invalidate villager cursor geometry while its feet remain known to navigation.
                    feet = self._navigation_entity_feet(entity.entity_id, None)
                    metadata = entities.observed_entity_metadata(entity.runtime_id)
                    if feet is not None and metadata is not None:
                        words = metadata[0].value, metadata[92].value
                        if not _player_flag(words, binding.ActorFlags.BABY):
                            box = _upright_box(feet, *size)
            if box is None and unresolved_near is not None and entity.position is not None:
                # A stock cushion is horizontally grid-aligned (Bedrock 26.50).
                # Its observed unit-or-smaller geometry can prove *horizontal*
                # separation from the walking sweep without proving vertical
                # geometry or assuming a non-colliding actor is transparent.
                protocol = self.packets.protocol.number
                if (passage_sweep is not None and entity.actor_type == "minecraft:cushion"
                        and entity.reported_velocity == (0., 0., 0.)
                        and ((protocol == 2225 and geometry is not None)
                             or (protocol == 2259 and blocks is not None and blocks._protocol == protocol
                                 and blocks._can_read_block_state()))):
                    metadata = entities.observed_entity_metadata(entity.runtime_id)
                    if geometry is not None:
                        width, height, scale = geometry.reported_width, geometry.reported_height, geometry.reported_scale
                    else:
                        # The 2259 cursor geometry remains unavailable; only the
                        # actual typed dimensions of this observed cushion are used.
                        width, height, scale = (None if metadata is None else _reported_dimension(metadata, key)
                                                for key in (53, 54, 38))
                    x, _, z = entity.position
                    if (scale == 1.0 and width is not None and 0 < width <= 1
                            and height is not None and 0 < height <= 1
                            and all(map(math.isfinite, entity.position))
                            and x == math.floor(x) + .5 and z == math.floor(z) + .5
                            and metadata is not None and all(k in metadata and metadata[k].type_id == 7
                                                             and isinstance(metadata[k].value, int) for k in (0, 92))):
                        words = metadata[0].value, metadata[92].value
                        flags = binding.ActorFlags
                        lo, hi = passage_sweep
                        if (not any(_player_flag(words, flag) for flag in
                                    (flags.HAS_COLLISION, flags.HAS_GRAVITY, flags.RIDING))
                                and (hi[0] <= x - .5 or x + .5 <= lo[0]
                                     or hi[2] <= z - .5 or z + .5 <= lo[2])):
                            continue
                if all(abs(axis - cell - .5) <= 2 for axis, cell in zip(entity.position, unresolved_near, strict=True)):
                    # An observed nearby actor without a current box cannot verify clearance.
                    yield unresolved_near, tuple(axis + 1 for axis in unresolved_near)
            if box is not None:
                # Bedrock rounds the world-space AABB endpoints to float32 before the overlap test.
                try:
                    low, high = (tuple(map(_float32, corner)) for corner in box)
                except OverflowError:
                    continue
                yield low, high

    async def navigate(self, blocks, goal: NavigationGoal, rules: NavigationRules, *,
                       ticks: int, timeout: float, follow: bool = False,
                       on_plan: Callable[[NavigationPlan], None] | None = None,
                       on_event: Callable[[NavigationEvent], None] | None = None,
                       edit_resources: _EditResources | None = None,
                       apply_edit: _ApplyEdit | None = None, click_passage=None, passage_permission=None) -> NavigationResult:
        _require_goal(goal)
        if not isinstance(rules, NavigationRules):
            raise TypeError("expected NavigationRules")
        if not isinstance(follow, bool):
            raise TypeError("follow must be a bool")
        if follow and not isinstance(goal, EntityNearGoal):
            raise TypeError("follow=True requires an EntityNearGoal")
        if follow and rules._ordinary_steps_only:
            option = "preserve_ordinary_route" if rules.preserve_ordinary_route else "step_regions"
            raise ValueError(f"{option} do not support follow=True")
        if not isinstance(ticks, int) or ticks < 0 or not 0 <= timeout < math.inf:
            raise ValueError("ticks must be a nonnegative integer and timeout finite and nonnegative")
        # Bind before notifying observers or waiting for movement ownership.
        start_world = blocks.dimension_id, self._dimension_epoch
        public_rules = rules._bind_dimensions(start_world[0])
        rules = public_rules._resolve_dimensions(start_world[0])
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        if on_event is None:
            return await self._navigate_goal(blocks, goal, rules, ticks, deadline=deadline, follow=follow,
                                             on_plan=on_plan, local_windows=True,
                                              edit_resources=edit_resources, apply_edit=apply_edit,
                                              click_passage=click_passage, passage_permission=passage_permission,
                                              start_world=start_world, plan_rules=public_rules)

        def emit(event: NavigationEvent) -> None:
            try:
                on_event(event)
            except (Exception, asyncio.CancelledError) as error:
                loop.call_exception_handler({
                    "message": "navigation observer failed", "exception": error, "callback": on_event,
                })

        emit(NavigationEvent("started", goal))
        try:
            result = await self._navigate_goal(
                blocks, goal, rules, ticks, deadline=deadline, follow=follow, on_plan=on_plan, emit_event=emit,
                local_windows=True, edit_resources=edit_resources, apply_edit=apply_edit,
                click_passage=click_passage, passage_permission=passage_permission,
                start_world=start_world, plan_rules=public_rules,
            )
        except asyncio.CancelledError:
            emit(NavigationEvent("finished", goal, reason="cancelled"))
            raise
        except Exception:
            emit(NavigationEvent("finished", goal, reason="error"))
            raise
        emit(NavigationEvent("finished", goal, result=result))
        return result

    async def approach_block(self, blocks, position: tuple[int, int, int], *,
                             ticks: int = 160, search_radius: int = 8,
                             vertical_radius: int = 4) -> BlockApproach:
        if not (0 <= ticks < math.inf and 0 <= search_radius < math.inf and 0 <= vertical_radius < math.inf):
            raise ValueError("ticks and search radii must be finite and nonnegative")
        rules = NavigationRules(int(search_radius), int(vertical_radius), allow_swimming=False,
                                allow_sprinting=False, allow_parkour=False, max_digs=0, max_placements=0)
        result = await self._navigate_goal(blocks, BlockFaceGoal(position), rules, ticks, legacy=True)
        status = {"unknown": "unobserved", "budget": "budget_exhausted"}.get(result.status, result.status)
        face = result.matches[0].face if result.matches else None
        return BlockApproach(status, result.frames, result.stand_position, face)

    def _tower_above_placement(self, landing: Cell) -> bool:
        return self._input_position is not None and self._input_position[1] - 1.62 > landing[1] + .01

    async def _observe_navigation_terrain(self, blocks, sections, current, *, await_announcement=False) -> bool:
        """Wait for satisfied coverage or a change that warrants a new search."""
        bounds = blocks._section_range(blocks.dimension_id)
        if bounds is None:
            return False
        positions = {key: tuple(axis << 4 for axis in key) for key in sorted(sections)
                     if bounds[0] <= key[1] < bounds[1]}
        previous_wake = self._navigation_wake
        wake = previous_wake or asyncio.Event()
        refused = False
        requested = None
        pending = None

        def reject(key):
            nonlocal refused
            if requested is not None and key == requested[0]:
                refused = True
                wake.set()

        async def submit(key, position, column):
            if (current() and not blocks._section_observed(key)
                    and blocks._requestable_column(position) is column):
                await blocks.request_sub_chunk(position)

        with ExitStack() as observers:
            self._navigation_wake = wake
            observers.callback(setattr, self, "_navigation_wake", previous_wake)
            if previous_wake is None:
                observers.callback(self.packets.subscribe_raw(lambda _: wake.set()))
                observers.callback(self.packets.subscribe_reader_end(lambda _: wake.set()))
            observers.callback(blocks._subscribe_sub_chunk_failures(reject))
            try:
                while True:
                    wake.clear()
                    if not current():
                        return True
                    if blocks._closed:
                        raise ConnectionError("world observation ended during navigation")
                    if pending is not None and pending.done():
                        pending.result()
                        pending = None
                    if requested is not None:
                        key, column = requested
                        if blocks._section_observed(key):
                            return True
                        if refused or blocks._requestable_column(positions[key]) is not column:
                            return False
                    else:
                        if any(map(blocks._section_observed, positions)):
                            return True
                        for key, position in positions.items():
                            column = blocks._requestable_column(position)
                            if column is not None:
                                requested = (key, column)
                                pending = asyncio.create_task(submit(key, position, column))
                                pending.add_done_callback(lambda _: wake.set())
                                break
                        else:
                            if not await_announcement or all(blocks.column_coverage((key[0], key[2])).announced
                                                             for key in positions):
                                return False
                    await wake.wait()
            finally:
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def _refresh_navigation_stance_terrain(self, blocks, missing, refreshed, current) -> bool:
        """Observe a new, requestable part of an unresolved initial stance."""
        bounds = blocks._section_range(blocks.dimension_id)
        if bounds is None or not current():
            return False
        needed = {key for key in missing - refreshed
                  if bounds[0] <= key[1] < bounds[1] and not blocks._section_observed(key)
                  and blocks._requestable_column(tuple(axis << 4 for axis in key)) is not None}
        if not needed or not await self._observe_navigation_terrain(blocks, needed, current):
            return False
        progress = {key for key in needed if blocks._section_observed(key)}
        refreshed.update(progress)
        return bool(progress) and current()

    async def _navigate_goal(self, blocks, goal, rules, ticks, *, deadline=None, legacy=False, preferred_goal=None,
                             follow: bool = False, local_windows: bool = False,
                             on_plan: Callable[[NavigationPlan], None] | None = None,
                             emit_event: Callable[[NavigationEvent], None] | None = None,
                             near_anchor: Callable[[], Point | None] | None = None,
                             near_clearance: Callable[[Point, Point], bool | None] | None = None,
                             settle_epoch: int | None = None,
                             edit_resources: _EditResources | None = None,
                             apply_edit: _ApplyEdit | None = None, click_passage=None, passage_permission=None,
                             start_world: tuple[int, int] | None = None, plan_rules: NavigationRules | None = None):
        self._require_prediction()
        loop = asyncio.get_running_loop()
        if near_anchor is not None:
            assert isinstance(goal, EntityNearGoal) and preferred_goal is None and not legacy and near_clearance is not None
        instances = self._navigation_instances(goal, preferred_goal)

        cleanup = ExitStack()
        death = None
        try:
            wake = asyncio.Event() if follow else None
            if wake is not None and goal._checks_identity and instances.get(goal.entity_id) is None:
                return NavigationResult("unknown", 0)
            if wake is not None and instances.get(goal.entity_id) is not None:
                entities = self._entities
                entity_id = goal.entity_id
                if entities._navigation_target(entity_id, exclude_dead=True) is None:
                    return NavigationResult("unknown", 0)
                target = entities._get_by_unique_id(entity_id)
                instance = instances[entity_id]
                death = loop.create_future()

                def observe_death(event):
                    if (death.done() or event.entity.entity_id != entity_id
                            or entities._actor_instance(event.entity.runtime_id) is not instance):
                        return
                    # The binding stays invalid for this call even if the ID is observed again.
                    instances[entity_id] = None
                    if goal._checks_identity:
                        instances[goal] = None
                    death.set_result(None)
                    wake.set()
                    if self._navigation_wake is wake:
                        if self._navigation_pose is not None:
                            self._navigation_pose.cancel()
                        self._cancel_navigation_edit()

                # Bind the subscription before awaiting the movement lock or a position.
                cleanup.callback(entities.subscribe_entity_health_events(
                    observe_death, kind="death", runtime_id=target.runtime_id,
                ))
            try:
                async with asyncio.timeout_at(deadline):
                    if death is not None:
                        async def acquire_action_lock():
                            await self._action_lock.acquire()
                            # Register ownership even when the death notification wins the race.
                            cleanup.callback(self._action_lock.release)

                        acquire = asyncio.create_task(acquire_action_lock())
                        try:
                            await asyncio.wait((acquire, death), return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            if not acquire.done():
                                acquire.cancel()
                            await asyncio.gather(acquire, return_exceptions=True)
                        if death.done():
                            return NavigationResult("unknown", 0)
                        acquire.result()
                    else:
                        if settle_epoch is None:
                            await self._action_lock.acquire()
                        elif not await self._acquire_recovery_stance(blocks, settle_epoch):
                            return NavigationResult("unknown", 0)
                        cleanup.callback(self._action_lock.release)
            except TimeoutError:
                if death is not None and death.done():
                    return NavigationResult("unknown", 0)
                return NavigationResult("budget", 0)
            if self._closing:
                raise ConnectionError("movement is closed")
            if follow:
                self._require_follow_reader()
            self._require_ground_input()
            self._require_prediction()
            if self._changing_dimension:
                return NavigationResult("unknown", 0)
            if start_world is not None and start_world != (blocks.dimension_id, self._dimension_epoch):
                return NavigationResult("unknown", 0)
            if deadline is not None and loop.time() >= deadline:
                return NavigationResult("budget", 0)
            if follow and instances.get(goal.entity_id) is None:
                return NavigationResult("unknown", 0)
            dimension, epoch = blocks.dimension_id, self._dimension_epoch
            self._stop_requested = False
            done = self._active_done = asyncio.Event()
            self._navigation_wake = wake
            try:
                if self._input_position is None:
                    if legacy and self._pending_landing is not None:
                        return NavigationResult("unreachable", 0)
                    wait_time = 15 if deadline is None else max(0, deadline - loop.time())
                    pose = self._navigation_pose = asyncio.create_task(self.wait_for_position_sync(wait_time))
                    try:
                        await asyncio.wait((pose,))
                        if pose.cancelled():
                            if self._stop_requested:
                                return NavigationResult("stopped", 0)
                            if follow and instances[goal.entity_id] is None:
                                return NavigationResult("unknown", 0)
                        pose.result()
                    except TimeoutError as error:
                        if follow:
                            self._require_follow_reader(error)
                            if instances[goal.entity_id] is None:
                                return NavigationResult("unknown", 0)
                        if legacy:
                            raise
                        return NavigationResult("budget", 0)
                    finally:
                        self._navigation_pose = None
                        if not pose.done():
                            pose.cancel()
                        await asyncio.gather(pose, return_exceptions=True)
                    self._require_ground_input()
                if follow and instances[goal.entity_id] is None:
                    return NavigationResult("unknown", 0)
                if self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch:
                    return NavigationResult("unknown", 0)
                if not legacy and not self._ray_pose_current:
                    return NavigationResult("unknown", 0)
                if wake is not None:
                    def wake_navigation(_):
                        wake.set()

                    cleanup.callback(self.packets.subscribe_raw(wake_navigation))
                    cleanup.callback(self.packets.subscribe_reader_end(wake_navigation))
                def speed_start_current():
                    return (not (self._stop_requested or self._server_disconnected or self._changing_dimension or self._closing)
                            and blocks.dimension_id == dimension and self._dimension_epoch == epoch
                            and (not follow or instances[goal.entity_id] is not None))

                while True:
                    if not self._confirm_ground_release_from_grounding():
                        return NavigationResult("unknown", 0, reason="input_release_unconfirmed")
                    start = self._foot_cell(self._input_position)
                    if rules.step_regions:
                        x, y, z = self._input_position
                        if not rules._region_entry((x, y - 1.62, z), start):
                            return NavigationResult("unreachable", 0, reason="region_start_forbidden")
                    inherited_speed = not legacy and near_anchor is None and self._observed_sprint_speed_at is not None
                    with blocks._track_missing_sections() if local_windows and ticks else nullcontext(()) as missing:
                        if not legacy and near_anchor is None and self._navigation_grounded_move(blocks):
                            self._rebase_grounded_move()
                        graph = self._navigation_graph(blocks, start, rules, legacy=legacy, ordinary_land=near_anchor is None)
                        start_status = self._navigation_start_status(graph, start)
                        # Fractional starts can need the calibrated walking model even to check their footing.
                        stance = (self._navigation_speed_stance(blocks)
                                  if inherited_speed and ticks and start_status is not None else None)
                    if stance is not None:
                        if (status := await self._request_navigation_ground_speed(
                            blocks, stance, deadline, current=speed_start_current,
                        )) is not None:
                            return NavigationResult(status, 0)
                        ticks -= 1
                        continue
                    if inherited_speed and start_status == "unreachable":
                        start_status = "unknown"
                    if start_status is None:
                        break
                    if start_status != "unknown" or not missing:
                        return NavigationResult(start_status, 0)
                    start_goal = self._navigation_goal(blocks, goal, instances,
                                                       visibility_budget=_VisibilityScanBudget(rules.max_expansions))
                    if start_goal.terrain_goal() is None:
                        return NavigationResult("unknown", 0)
                    pose = self._pose_generation

                    def current_start():
                        return (not (self._stop_requested or self._changing_dimension or self._server_disconnected)
                                and blocks.dimension_id == dimension and self._dimension_epoch == epoch
                                and (not follow or instances[goal.entity_id] is not None)
                                and self._pose_generation == pose and self._input_position is not None
                                and self._foot_cell(self._input_position) == start)

                    terrain_timeout = asyncio.timeout_at(deadline)
                    try:
                        async with terrain_timeout:
                            observed = await self._observe_navigation_terrain(blocks, missing, current_start)
                    except TimeoutError:
                        if not terrain_timeout.expired():
                            raise
                        return NavigationResult("budget", 0)
                    if self._server_disconnected:
                        self._raise_server_disconnected()
                    if (self._changing_dimension or blocks.dimension_id != dimension or self._dimension_epoch != epoch
                            or not self._ray_pose_current or not observed or (follow and instances[goal.entity_id] is None)):
                        return NavigationResult("unknown", 0)
                    if self._stop_requested:
                        return NavigationResult("stopped", 0)
                self._pending_landing = None
                mining_evidence = _NavigationMiningEvidence()
                try:
                    result = await self._navigate_from(
                        blocks, goal, rules, ticks, start, dimension, epoch, deadline, legacy,
                        instances=instances, preferred_goal=preferred_goal, on_plan=on_plan, emit_event=emit_event,
                        near_anchor=near_anchor, near_clearance=near_clearance, follow_wake=wake,
                        graph=graph, local_windows=local_windows, speed_start_current=speed_start_current,
                        edit_resources=edit_resources, apply_edit=apply_edit,
                        click_passage=click_passage, passage_permission=passage_permission,
                        plan_rules=rules if plan_rules is None else plan_rules,
                        record_mining_release=mining_evidence.observed,
                    )
                except (Exception, asyncio.CancelledError) as error:
                    mining_evidence.attach(error)
                    raise
                # The edit task and its release have drained, even if the
                # terminal result was selected by interruption first.
                return mining_evidence.outcome(result)
            finally:
                self._navigation_ground_speed = None
                self._navigation_wake = None
                self._active_done = None
                done.set()
        except Exception as error:
            if follow and not isinstance(error, ConnectionError):
                self._require_follow_reader(error)
            raise
        finally:
            cleanup.close()

    async def _navigate_from(self, blocks, goal, rules, ticks, start, dimension, epoch, deadline, legacy, *,
                             instances, preferred_goal=None, on_plan: Callable[[NavigationPlan], None] | None = None,
                             emit_event: Callable[[NavigationEvent], None] | None = None,
                             near_anchor=None, near_clearance=None, follow_wake: asyncio.Event | None = None,
                             graph, speed_start_current, local_windows=False, edit_resources=None, apply_edit=None,
                             click_passage=None,
                             passage_permission=None, plan_rules, record_mining_release):
        calibrated = graph.allow_gap
        inherited_sprint = self._observed_sprint_speed_at is not None
        grass_path_walking = graph.grass_path_walking
        ordinary_land = grass_path_walking is not None
        if legacy and not any(map(graph.in_bounds, _block_face_cells(goal.position))):
            return NavigationResult("unreachable", 0)
        self._clear_manual_input()

        loop = asyncio.get_running_loop()
        timeout = asyncio.timeout_at(deadline)
        accepted_level = start[1]
        submitted = expanded = 0
        remaining = ticks
        release_input = False
        release_sneak = False
        release_walk_height = None
        edge_entry = None
        shore_entry = None
        stair_release_unconfirmed = False
        release_ground_step = None
        release_direct_coast = False
        release_ice_cruise = False
        ladder_deck = None
        water_runout = None
        water_footing = None
        water_window_approach = None
        use_ground_velocity = not legacy and (
            self._observed_ground is not False or self._descent_has_footing(blocks, start[1])
            or self._idle_contact_at(blocks, start[1]) is not None
        )
        rolling = False
        corner_corridor = last_cruise_corridor = recenter_corridor = None
        parkour_ground_cells = ()
        parkour_landing_stamp = None
        unsettled_walkoff = None
        skipped_corner = None
        recovered_sprint = None
        last_ground_release = None
        dry_paced_step = None
        route_observation_sequence = self._position_sequence
        recovered_walk_cells = set()
        airborne_walk_recovery = False
        sprint_start = sprint_corridor = None
        used_ascents = set()
        ascent_grounding = None
        aimed_cell = None
        budget_arrival = False
        parked = False
        follow_wait = None
        follow_search = None
        follow_approach = None
        route = None
        refreshed_stance_sections = set()
        original_goal = goal
        active_plan = None
        terrain_prefix = False
        pending_error = None
        window_origins = {start} if local_windows else None
        side_observation_used = False
        clipped_observation_requests = set()
        moving_anchors = ()
        planned_edit = None
        planned_passage = None
        passage_pause = False
        passage_hold = False
        blocked_passage_motion = None
        blocked_passage_brake = None
        opened_passages = {}
        shared_passages = {}
        graph.shared_passages = shared_passages
        has_passage_permissions = bool(rules.allow_open_doors or rules.open_passages or rules.pressure_passages)
        deferred_shared_passages = set()
        pressure_passages = {}
        unrestored_passage = None
        passage_arrival = None
        passage_cleanup = ExitStack()
        edit_stamp = proof_eye = replacement_plan = None
        proof_handoffs = resume_handoffs = ()
        confirmed_window_edit = False
        detour_proof_used = False
        edit_proof_stale = False
        digs = placements = 0
        edit_submitted = False
        edits_enabled = (apply_edit is not None and edit_resources is not None
                         and (rules.max_digs != 0 or rules.max_placements != 0))
        walk_slot_ns = None
        walk_completed_ns = 0
        gap_walk_origin = None
        gap_offcenter_origin = gap_entry_tail = None
        gap_tail_started = False
        gap_side_corridor = None
        gap_side_frames = 0
        gap_recenter_leading = False
        gap_recenter_ahead = None
        direct_walk_failed = False
        local_window_attempt = None
        staging_window = False
        ground_contact_pose = ground_contact_position = None
        if rules.pressure_passages and self._supported_pressure_carpet_start(graph, start):
            ground_contact_pose = self._unreported_ground_pose(blocks)
            ground_contact_position = self._input_position
        tread_walk_height = path_walk_height = carpet_walk_height = None
        tread_contact_sweep = None
        tread_uses_traversal = False
        path_frames = ()

        def report_adopted_plan(plan: NavigationPlan) -> None:
            nonlocal pending_error
            assert on_plan is not None
            try:
                on_plan(plan)
            except (Exception, asyncio.CancelledError) as error:
                # Keep the callback failure if the deadline interrupts cleanup.
                pending_error = error
                raise

        async def wait_walk_slot(slot_ns):
            while True:
                now_ns = perf_counter_ns()
                slot_ns = _skip_expired_input_slots(slot_ns, now_ns)
                delay_ns = slot_ns - now_ns
                if delay_ns <= 0:
                    return slot_ns
                await asyncio.sleep(delay_ns / 1e9)

        async def finish_walk_segment():
            nonlocal walk_slot_ns
            if walk_slot_ns is None:
                return False
            finish_ns = max(walk_slot_ns, walk_completed_ns + TICK_PERIOD_NS)
            walk_slot_ns = None
            delay_ns = finish_ns - perf_counter_ns()
            if delay_ns <= 0:
                return False
            await asyncio.sleep(delay_ns / 1e9)
            return True

        flat_watch = _FlatRouteWatch(dimension)

        def notice_block_change(change):
            flat_watch.block_changed(change.after.position, active=route is not None,
                                     accepted_level=accepted_level)

        def notice_section_replacement(observed_dimension, section):
            flat_watch.section_replaced(observed_dimension, section, active=route is not None)

        @asynccontextmanager
        async def watch_flat_route():
            with ExitStack() as watches:
                if ordinary_land:
                    watches.callback(blocks.subscribe_block_changes(notice_block_change, dimension_id=dimension))
                    watches.callback(blocks._subscribe_section_replacements(notice_section_replacement))
                yield

        def outcome(status, cell=None, matches=(), *, reason=None):
            restoration = unrestored_passage
            if restoration is None and (opened_passages or pressure_passages):
                restoration = "passage_restore_unconfirmed"
            if restoration is not None:
                reason = reason or restoration
                if status not in ("stopped", "rejected"):
                    status = "unknown"
            if reason is None and (stair_release_unconfirmed or (airborne_walk_recovery
                    and self._unconfirmed_ground_release_tick is not None)):
                reason = "input_release_unconfirmed"
            return NavigationResult(status, submitted, expanded, cell, matches, reason)

        def invalidate(reason, *, preserve_cruise=False):
            nonlocal route, active_plan, corner_corridor, last_cruise_corridor, recenter_corridor, planned_edit
            nonlocal terrain_prefix, edge_entry, shore_entry, water_window_approach, follow_approach
            nonlocal planned_passage, passage_pause
            # A new target can replace the path while the current footprint still
            # straddles a cell from the previous, already checked cruise.
            if route is not None and (preserve_cruise or (follow_wake is not None and reason == "goal_unmatched")):
                recenter_corridor = last_cruise_corridor
            elif not (reason == "position_changed" and recenter_corridor is not None
                      and self._teleport_pending is None
                      and self._foot_cell(self._input_position) in recenter_corridor):
                recenter_corridor = None
            route = corner_corridor = last_cruise_corridor = None
            water_window_approach = None
            edge_entry = None
            shore_entry = None
            planned_edit = None
            terrain_prefix = False
            follow_approach = None
            planned_passage = None
            passage_pause = False
            plan, active_plan = active_plan, None
            if emit_event is not None and plan is not None:
                emit_event(NavigationEvent("invalidated", original_goal, plan=plan, reason=reason))

        abandon = partial(_abandon_navigation, invalidate, outcome)

        def at_center(cell, x, z):
            return math.hypot(cell[0] + 0.5 - x, cell[2] + 0.5 - z) <= 0.12

        def horizontal_speed():
            return max(abs(self._velocity[0]), abs(self._velocity[2]))

        def reached_cell(cell, x, z):
            return at_center(cell, x, z) and (not use_ground_velocity or horizontal_speed() < _REST_SPEED)

        def continues_paced_walk(current, x, z, deck_walk):
            if not route or not use_ground_velocity or deck_walk or remaining <= 0:
                return False
            head = route[0]
            # Allow recentering and ordinary adjacent legs. A candidate handoff
            # needs its full interval before the budgeted goal check.
            if (head[1] != anchor[1] or abs(head[0] - anchor[0]) + abs(head[2] - anchor[2]) > 1
                    or reached_cell(head, x, z) or graph.is_door(anchor) or graph.is_door(head)
                    or sprint_start is not None
                    or self._observed_sprint_speed_at is not None and math.isclose(self._movement_speed, .13, abs_tol=1e-6)):
                return False
            if current == head and len(route) > 1:
                following = route[1]
                # A long level edge requires a stop at the head, so approaching
                # and braking for that stop still belong to the walking segment.
                return following[1] == head[1] and not graph.is_door(following)
            return True

        def partial_advances(current_goal, endpoint):
            distance = graph._window_metric(current_goal, static_progress=True)
            if distance is None:
                return False
            if distance(endpoint) < distance(graph.origin):
                return True
            # A complete verified detour proof may authorize its exact next
            # window center, not an arbitrary backwards partial route.
            return bool(active_plan is not None and active_plan.status == "partial"
                        and active_plan.goal == current_goal.goal and active_plan.endpoint == endpoint
                        and proof_handoffs and proof_handoffs[0].detour
                        and proof_handoffs[0].stance == endpoint and handoff_open(proof_handoffs[0]))

        def handoff_open(handoff):
            source, destination = handoff.stance, handoff.next_cell
            dx, dz = destination[0] - source[0], destination[2] - source[2]
            dx, dz = (dx > 0) - (dx < 0), (dz > 0) - (dz < 0)
            graph.ascent_jump_boost = self._navigation_ascent_boost(blocks)
            ascent_start = self._navigation_ascent_start(graph.ascent_jump_boost)
            return graph._window_handoff_open(source, destination, dx, dz, ascent_start=ascent_start)

        dry_cruise_stance = partial(_dry_cruise_stance, blocks)

        def lowered_path_plane(y, eye_y):
            return grass_path_walking is not None and abs(eye_y - (y + 1.62 - 1 / 16)) <= .001

        def cruise_stance(y, eye_y):
            if lowered_path_plane(y, eye_y):
                return lambda cell: blocks._dry_grass_path_stance(cell) is True
            return dry_cruise_stance

        def water_has_footing(level):
            if (water_footing is None or self._teleport_pending is not None or self._jump_floor_y is not None
                    or self._swimming is not False):
                return False
            generation, sequence, deck = water_footing
            if (self._pose_generation != generation or self._position_sequence != sequence
                    or sequence == self._external_motion_position_sequence):
                return False
            x, y, z = self._input_position
            return (abs(y - (level + 1.62)) <= .001
                    and all(blocks._flat_stance(cell) is True
                            and blocks._dry_full_support((cell[0], cell[1] - 1, cell[2]),
                                                         excluded=_UNSTABLE_WATER_FOOTING) is True
                            for cell in deck | _walking_footprint(level, x, z)))

        def cruise_has_footing(level):
            if ladder_deck is not None and level == ladder_deck[0] and ladder_has_footing(self._input_position):
                return True
            if self._descent_has_footing(blocks, level):
                return True
            if water_has_footing(level):
                return True
            if self._observed_ground is not None:
                return self._observed_ground
            if path_has_footing(level):
                return True
            # A centered teleport can leave grounding unreported on stock BDS.
            # Ordinary flat cruise can prove its present support without
            # changing the server-derived grounding state.
            return (ordinary_land and self._teleport_pending is None
                    and self._pending_landing is None and self._fall_velocity is None
                    and self._at_standing_height(level, tolerance=.001)
                    and all(map(dry_cruise_stance, _walking_footprint(
                        level, self._input_position[0], self._input_position[2]))))

        def sprint_motion():
            if sprint_start is None or self._pose_generation != sprint_start[1]:
                return False
            boost = self._observed_sprint_speed_at
            owned_boost = (boost is not None
                           and boost[1] == sprint_start[1] and boost[0] >= sprint_start[0]
                           and self._ground_speed_pose_matches(boost[3], self._ground_speed_pose()))
            return (self._standard_motion(blocks, owns_sprint=owned_boost)
                    and not (self._swimming or self._incompatible_pose()))

        def cruise_target(anchor, route):
            if (not ordinary_land or not use_ground_velocity
                    or len(route) < 2):
                return None
            footing = cruise_has_footing(anchor[1])
            if (not footing and self._idle_contact_at(blocks, anchor[1]) is None
                    or not (sprint_motion() if sprint_start is not None else self._flat_cruise_motion(blocks, anchor[1]))):
                return None
            x, eye_y, z = self._input_position
            # Start lowered-path cruising from a settled stance, not while
            # correcting the nominal height reported during entry or teleport.
            if lowered_path_plane(anchor[1], eye_y) and not (rolling or reached_cell(anchor, x, z)):
                return None
            first, second = route[0], route[1]
            dx, dz = first[0] - anchor[0], first[2] - anchor[2]
            if (abs(dx) + abs(dz) == 1 and anchor[1] == first[1] == second[1]
                    and second == (first[0] + dx, first[1], first[2] + dz)
                    and graph.edge(first, second) is True):
                corridor = anchor, first, second
                if not footing:
                    if all(map(dry_cruise_stance, corridor)):
                        return second
                elif (all(map(cruise_stance(anchor[1], eye_y), corridor))
                      or (calibrated and mixed_cruise(corridor))):
                    return second
            return None

        def sprint_runout(anchor, route, extra, *, deck_walk, descent_walk, idle_contact):
            # Reserve the last two cells of the straight leg for braking and walking.
            length = 4 if sprint_start is None else 3
            if (deck_walk or descent_walk or water_footing is not None or idle_contact is not None
                    or not calibrated or not rules.allow_sprinting or extra is None or len(route) < length
                    or self._navigation_hunger is None
                    or (sprint_start is None and not self._standard_ground_motion(blocks))
                    or self._teleport_pending is not None or not self._at_standing_height(anchor[1], tolerance=.001)):
                return None
            first = route[0]
            if not all(map(dry_cruise_stance, (anchor, first, extra))):
                return None
            runout = tuple(islice(route, length))
            for step, cell in enumerate(runout[2:], start=2):
                if cell != tuple(a + step * (b - a) for a, b in zip(first, extra)) or not dry_cruise_stance(cell):
                    return None
            hunger = self._navigation_hunger()
            flags = self.packets.protocol.binding.ActorFlags
            if (hunger is None or not math.isfinite(hunger) or hunger <= 6
                    or self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM)):
                return None
            return anchor, *runout

        def corner_clearance(anchor, route, *, allow_wide):
            if (rules._ordinary_steps_only or not ordinary_land or not use_ground_velocity or not calibrated
                    or not cruise_has_footing(anchor[1]) or not self._standard_ground_motion(blocks)
                    or len(route) < 2):
                return None
            eye_y = self._input_position[1]
            pivot, exit_cell = route[0], route[1]
            ax, ay, az = (b - a for a, b in zip(anchor, pivot))
            bx, by, bz = (b - a for a, b in zip(pivot, exit_cell))
            if (ay or by or abs(ax) + abs(az) != 1 or abs(bx) + abs(bz) != 1
                    or ax * bx + az * bz or graph.edge(pivot, exit_cell) is not True):
                return None
            stance = cruise_stance(anchor[1], eye_y)
            flat_turn = ((self._at_standing_height(anchor[1], tolerance=.001) or lowered_path_plane(anchor[1], eye_y))
                         and all(graph.in_bounds(cell) and stance(cell) for cell in (pivot, exit_cell)))
            # The outside of the turn can be touched by the body as momentum
            # changes direction. It is clearance, not a new planned waypoint.
            outer = (pivot[0] + ax, pivot[1], pivot[2] + az)
            outer_exit = (exit_cell[0] + ax, exit_cell[1], exit_cell[2] + az)
            wide = (pivot, anchor, exit_cell, outer, outer_exit)
            if allow_wide and (flat_turn and all(graph.in_bounds(cell) and stance(cell)
                                                 for cell in (anchor, outer, outer_exit)) or mixed_cruise(wide)):
                return wide
            return (pivot, exit_cell) if flat_turn else None

        def ground_directions(dx, dz, *, ice=False, sideways=False):
            yaw = math.atan2(-dx, dz)
            if sideways:
                yaw += math.pi / 2
            self._set_facing(self._rotation[0], math.degrees(yaw))
            if ice:
                return self._ground_target_directions(dx, dz, yaw, ice_cruise=True)
            return self._ground_target_directions(dx, dz, yaw)

        def check_parkour_ground_step(origin, proposal):
            x, y, z = origin
            nx, ny, nz = proposal
            level = parkour_ground_cells[0][1]
            stop_x = x + (nx - x) / (1 - _GROUND_FRICTION)
            stop_z = z + (nz - z) / (1 - _GROUND_FRICTION)
            if (abs(y - (level + 1.62)) > .001 or ny != y
                    or not _parkour_ground_sweep(blocks, parkour_ground_cells, (x, float(level), z),
                                                  (stop_x, float(level), stop_z))):
                raise _StraightWalkUnsafe

        def parkour_pose_stamp():
            return (self._pose_generation, self._position_sequence, self._correction_count,
                    self._prediction_pose_revision)

        def carpet_leg(source, destination):
            return (graph.carpet_walking and source[1] == destination[1]
                    and (blocks._walking_carpet(source) or blocks._walking_carpet(destination)))

        def ladder_has_footing(position):
            if (ladder_deck is None or position is None or self._teleport_pending is not None
                    or self._jump_floor_y is not None):
                return False
            level, deck, descent, generation, validate = ladder_deck
            x, y, z = position
            footprint = _walking_footprint(level, x, z)
            return (self._server_grounding is descent and self.position is descent[2]
                    and self._observed_ground is False and self._pose_generation == generation
                    and abs(y - (level + 1.62)) <= .001 and self._standard_ground_motion(blocks)
                    and footprint.issubset(deck) and all(map(dry_cruise_stance, footprint))
                    and (validate is None or validate()))

        def verified_flat_approach(source, observed, *, mixed_surfaces=False, carried=None):
            origin, prefix = carried if carried is not None else (flat_walk_origin, ())
            if (observed is None or origin is None or self._teleport_pending is not None
                    or source not in plan.nodes
                    or (prefix and prefix[-1] != plan.nodes[0]) or (not prefix and source == plan.nodes[0])):
                return ()
            start_tick, generation, start_position = origin
            if self._pose_generation != generation:
                return ()
            # Flat walking may leave the last observed pose at the start, or
            # receive a newer ground correction within the verified approach.
            approach = prefix[:-1] + plan.nodes[:plan.nodes.index(source) + 1]
            ground = self._server_grounding
            confirmed = (ground is not None and ground[1] and observed is ground[2]
                         and self._ground_correction_tick == ground[0] >= start_tick
                         and _walking_footprint(source[1], observed[0], observed[2]).issubset(approach))
            if observed is not start_position and not confirmed:
                return ()
            legs = tuple(zip(approach, approach[1:]))
            if not all(a[1] == b[1] and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1 for a, b in legs):
                return ()
            if mixed_surfaces:
                return approach if all(walk_leg(a, b) is True for a, b in legs) else ()
            return approach if all(map(dry_cruise_stance, approach)) else ()

        def walked_flat_to(source, observed, *, mixed_surfaces=False):
            return bool(verified_flat_approach(source, observed, mixed_surfaces=mixed_surfaces))

        def flat_walk_start(cell):
            if dry_cruise_stance(cell) and self._at_standing_height(cell[1], tolerance=.001):
                return True
            if not graph.allow_lower_slab_lane or not ordinary_land:
                return False
            carpet = graph.carpet_walking and blocks._walking_carpet(cell)
            return ((carpet or blocks._dry_grass_path_stance(cell) is True)
                    and self._navigation_start_is_standing(blocks, cell, grass_path_walking, carpet=carpet))

        def carpet_height(cells, x, z):
            predicted = self._observed_ground is None
            if (not self._standard_ground_motion(blocks) or self._observed_ground is False
                    or self._jump_floor_y is not None or predicted and not unreported_contact()
                    or any((graph.walk_stance(cell) if graph.is_door(cell)
                            else blocks._carpet_walk_stance(cell, allow_path=True)) is not True for cell in cells)):
                raise _StraightWalkUnsafe
            passage_footprint = predicted and any(
                graph.is_door(cell) or ((state := blocks.observed_block_state(cell)) is not None
                                        and state.name.endswith("_pressure_plate"))
                for cell in cells
            )

            def height(px, pz):
                footprint = _walking_footprint(cells[0][1], px, pz)
                if not footprint.issubset(cells):
                    raise _StraightWalkUnsafe
                # The feet stay raised while any of their footprint overlaps carpet.
                support = max(1 if blocks._walking_carpet(cell) else
                              -1 if blocks._dry_grass_path_stance(cell) is True else 0 for cell in footprint)
                feet = (px, cells[0][1] + support / 16, pz)
                # Plain carpet walking shares the ordinary dry-floor contact checks.
                if predicted and (blocks._level_walk_clearance(feet, feet) is not True
                                  or passage_footprint and any(not carpet_column_clear(cell) for cell in footprint)):
                    raise _StraightWalkUnsafe
                return feet[1] + 1.62

            if predicted:
                ox, oy, oz = self._input_position
                if abs(oy - height(ox, oz)) > .001:
                    raise _StraightWalkUnsafe
            return height(x, z)

        def carpet_column_clear(cell):
            x, y, z = cell
            boxes = tuple(self._navigation_placement_boxes(blocks, unresolved_near=cell))
            return not any(_placement_blocked((x, level, z), boxes) for level in (y, y + 1))

        def carpet_has_footing(cell):
            if self._observed_ground is not None or not graph.carpet_walking:
                return False
            x, y, z = self._input_position
            footprint = _walking_footprint(cell[1], x, z)
            if not any(map(blocks._walking_carpet, footprint)):
                return False
            try:
                return abs(y - carpet_height(tuple(footprint), x, z)) <= .001
            except _StraightWalkUnsafe:
                return False

        def path_height(path, full, x, z, *, neutral_sprint=False):
            eligible = neutral_sprint_motion() if neutral_sprint else grass_path_walking()
            if (not eligible or self._observed_ground is False or self._jump_floor_y is not None
                    or blocks._dry_grass_path_stance(path) is not True
                    or blocks._flat_stance(full, allow_vegetation=True) is not True):
                raise _StraightWalkUnsafe

            def height(px, pz):
                footprint = _walking_footprint(path[1], px, pz)
                if not footprint.issubset((path, full)):
                    raise _StraightWalkUnsafe
                # Ordinary support wins until the whole footprint is on the lower path.
                return path[1] + 1.62 - (0 if full in footprint else 1 / 16)

            if self._observed_ground is None:
                ox, oy, oz = self._input_position
                if (not unreported_contact() or not dry_cruise_stance(full)
                        or not graph.in_bounds(path) or not graph.in_bounds(full)
                        or abs(oy - height(ox, oz)) > .001):
                    raise _StraightWalkUnsafe
            return height(x, z)

        def path_has_footing(level):
            if grass_path_walking is None or not unreported_contact() or not grass_path_walking():
                return False
            x, y, z = self._input_position
            footprint = _walking_footprint(level, x, z)
            paths = {cell for cell in footprint if blocks._dry_grass_path_stance(cell) is True}
            full = footprint - paths
            height = level + 1.62 - (0 if full else 1 / 16)
            return (bool(paths) and abs(y - height) <= .001 and all(map(dry_cruise_stance, full))
                    and all(map(graph.in_bounds, footprint)))

        def dry_surface_level(cell):
            if graph.carpet_walking and blocks._walking_carpet(cell):
                return 1 if blocks._carpet_walk_stance(cell) is True else None
            if grass_path_walking is not None and blocks._dry_grass_path_stance(cell) is True:
                return -1
            return 0 if dry_cruise_stance(cell) else None

        def neutral_sprint_motion():
            return self._standard_motion(blocks, owns_sprint=True) and not (
                self._sprint_key or self._sprinting or self._swimming or self._incompatible_pose())

        def mixed_surface_height(corridor, x, z, *, neutral_sprint=False, predicted_contact=False):
            level = corridor[0][1]
            eligible = neutral_sprint_motion() if neutral_sprint else self._standard_ground_motion(blocks)
            if ((self._observed_ground is not True and not predicted_contact) or self._teleport_pending is not None
                    or self._jump_floor_y is not None or not eligible):
                raise _StraightWalkUnsafe

            def height(px, pz):
                footprint = _walking_footprint(level, px, pz)
                if not footprint.issubset(corridor):
                    raise _StraightWalkUnsafe
                surfaces = tuple(map(dry_surface_level, footprint))
                if None in surfaces:
                    raise _StraightWalkUnsafe
                return level + 1.62 + max(surfaces) / 16

            ox, oy, oz = self._input_position
            origin_height = height(ox, oz)
            if abs(oy - origin_height) > .001:
                raise _StraightWalkUnsafe
            return origin_height if (x, z) == (ox, oz) else height(x, z)

        def mixed_cruise(corridor):
            if self._observed_ground is not True or not all(map(graph.in_bounds, corridor)):
                return False
            levels = tuple(map(dry_surface_level, corridor))
            if None in levels or not any(levels):
                return False
            x, _, z = self._input_position
            try:
                mixed_surface_height(corridor, x, z)
            except _StraightWalkUnsafe:
                return False
            return True

        def check_surface_coast(walk_height, origin, proposal):
            dx, dz = ((proposal[i] - origin[i]) / (1 - _GROUND_FRICTION) for i in (0, 2))
            if max(abs(dx), abs(dz)) >= 1:
                raise _StraightWalkUnsafe
            # With less than one column of travel per axis, the corner footprints
            # cover every cell that can be touched before the neutral coast ends.
            for x in (origin[0], origin[0] + dx):
                for z in (origin[2], origin[2] + dz):
                    walk_height(x, z)

        def check_cruise_step(origin, proposal, corridor, *, neutral_sprint=False, sprinting=False):
            # Bound one proposed frame plus all subsequent neutral coasting,
            # not just the frame endpoint (or the feet centre).
            if sprinting:
                eligible = sprint_motion() and self._sprint_key
            elif neutral_sprint:
                eligible = neutral_sprint_motion()
            else:
                eligible = self._flat_cruise_motion(blocks, corridor[0][1])
            if not eligible:
                raise _StraightWalkUnsafe
            check_cruise_coast(origin, proposal, corridor)

        def check_cruise_coast(origin, proposal, corridor=None, *, idle_contact=False):
            y = self._foot_cell(origin)[1] if corridor is None else corridor[0][1]
            if proposal[1] != origin[1] or not (idle_contact or cruise_has_footing(y)):
                raise _StraightWalkUnsafe
            bounds = []
            for axis in (0, 2):
                start = origin[axis]
                end = start + (proposal[axis] - start) / (1 - _GROUND_FRICTION)
                bounds.append(range(math.floor(min(start, end) - _PLAYER_HALF_WIDTH),
                                    math.floor(max(start, end) + _PLAYER_HALF_WIDTH) + 1))
            allows_cell = graph.in_bounds if corridor is None else corridor.__contains__
            stance = dry_cruise_stance if corridor is None or idle_contact else cruise_stance(y, origin[1])
            for x in bounds[0]:
                for z in bounds[1]:
                    cell = (x, y, z)
                    if not allows_cell(cell) or not stance(cell):
                        raise _StraightWalkUnsafe

        def check_contact_cruise(origin, proposal, corridor):
            if not all(graph.in_bounds(cell) and dry_cruise_stance(cell) for cell in corridor):
                raise _StraightWalkUnsafe
            check_cruise_coast(origin, proposal, corridor, idle_contact=True)
            check_level_coast(origin, proposal)

        def check_dry_planning_coast(origin, proposal):
            if (self._observed_ground is not True or not neutral_sprint_motion()
                    or self._position_sequence == self._external_motion_position_sequence
                    or not self._navigation_edge_pose(self._foot_cell(origin)[1])):
                raise _StraightWalkUnsafe
            check_cruise_coast(origin, proposal)

        def check_level_coast(origin, proposal, *, stay_in=None):
            feet = (origin[0], origin[1] - 1.62, origin[2])
            if proposal[1] != origin[1]:
                raise _StraightWalkUnsafe
            dx, dz = proposal[0] - origin[0], proposal[2] - origin[2]
            while True:
                end = (feet[0] + dx, feet[1], feet[2] + dz)
                if stay_in is not None and any(math.floor(end[i]) != stay_in[i] for i in (0, 2)):
                    raise _StraightWalkUnsafe
                if blocks._level_walk_clearance(feet, end) is not True:
                    raise _StraightWalkUnsafe
                dx, dz = _horizontal_velocity(dx, dz, True)
                if not (dx or dz):
                    break
                feet = end

        def check_entry_coast(origin, proposal, *, stay_in=None, shore=None):
            level = self._foot_cell(origin)[1]
            if shore is not None:
                if self._navigation_shore_pose(blocks, level) != shore or proposal[1] != origin[1]:
                    raise _StraightWalkUnsafe
                feet = (origin[0], origin[1] - 1.62, origin[2])
                # Friction can change while leaving the water column. Prove
                # the whole neutral runout at the slower observed ice decay.
                stop = tuple(origin[i] + (proposal[i] - origin[i]) / (1 - _ICE_RETENTION) for i in (0, 2))
                if (not graph.in_bounds((math.floor(stop[0]), level, math.floor(stop[1])))
                        or blocks._level_walk_clearance(feet, (stop[0], feet[1], stop[1]),
                                                       shore=blocks._overhangs_water(feet)) is not True):
                    raise _StraightWalkUnsafe
                return
            if not self._navigation_edge_pose(level, blocks):
                raise _StraightWalkUnsafe
            check_level_coast(origin, proposal, stay_in=stay_in)

        def recoverable_sprint(corridor=None):
            marker = self._observed_sprint_speed_at
            if (marker is None or not self._ground_speed_pose_matches(marker[3], self._ground_speed_pose())
                    or not math.isclose(self._movement_speed, .13, abs_tol=1e-6)):
                return False
            tick, generation, received_tick, _ = marker
            age = self._tick - tick
            # The stock boost can arrive after two further inputs during a
            # checked turn or the dry runout of a confirmed water crossing.
            delayed = False
            if age == 3 and received_tick == self._tick:
                delayed = corner_corridor is not None
                if not delayed and water_runout is not None and corridor is not None:
                    landed_generation, landed_position, cells = water_runout
                    delayed = (landed_generation == generation and landed_position is self.position
                               and self._observed_ground is True and self._teleport_pending is None
                               and all(cell in cells for cell in corridor))
            if not (0 < age <= 2 or delayed):
                return False
            if recovered_sprint is None or recovered_sprint[1] != generation:
                return True
            # A newer copy of the same boost is still part of the old sprint.
            reset = self._observed_walk_speed_at
            return reset is not None and reset[1] == generation and recovered_sprint[0] < reset[0] < tick

        async def release_sprint(corridor, walk_args, *, mixed_surface=False, last_walk_tick=None, path_walk=None,
                                 passage_coast=None):
            nonlocal recovered_sprint, remaining, release_input, release_ground_step, release_walk_height
            marker = self._observed_sprint_speed_at
            pose_revision = self._prediction_pose_revision
            plan = active_plan
            path_pose = self._unreported_ground_pose(blocks) if path_walk is not None else None
            prior = path_frames[-1] if path_walk is not None and path_frames else None
            prior_release = last_ground_release if path_walk is None else None
            previous_wake = self._navigation_wake
            wake = self._navigation_wake = previous_wake or asyncio.Event()
            self._sprint_reset_walk_tick = last_walk_tick
            checked = stop_tick = None

            def check_passage_stop(origin, proposal):
                nonlocal checked
                if (self._stop_requested or not dimension_is_current() or self._input_position is not origin
                        or self._observed_ground is not True
                        or not self._ground_speed_pose_matches(marker[3], self._ground_speed_pose())
                        or self._position_sequence == self._external_motion_position_sequence
                        or not neutral_sprint_motion()):
                    raise _StraightWalkUnsafe
                check_passage_brake(origin, proposal, passage_coast)
                checked = origin, proposal

            def submit_passage_stop(tick):
                nonlocal stop_tick, release_input
                check_passage_stop(*checked)
                stop_tick = tick
                release_input = True

            def can_wait():
                return (not (self._stop_requested or self._server_disconnected)
                        and self._pose_generation == marker[1] and dimension_is_current())

            def current_passage_stop():
                stop = self._ground_stop_input
                return (stop is not None and stop[0][0] == tick == stop_tick
                        and self._ground_speed_input_current(stop[0]))

            def matches_release(reset_tick):
                if passage_coast is not None:
                    return reset_tick == tick and current_passage_stop()
                if reset_tick in (tick, last_walk_tick):
                    return True
                if path_walk is not None:
                    if prior is None:
                        return False
                    prior_tick, prior_plan, prior_pose, neutral = prior
                    return (neutral and prior_tick == reset_tick == tick - 1
                            and prior_plan is plan and prior_pose == path_pose)
                # The server may acknowledge the checked neutral frame just before this release.
                return (prior_release is not None and reset_tick == tick - 1 == prior_release[0]
                        and prior_release[1] == gap_prediction_stamp() and prior_release[2] is active_plan)

            try:
                if mixed_surface or path_walk is not None:
                    height = (partial(mixed_surface_height, corridor, neutral_sprint=True) if path_walk is None
                              else partial(path_walk, neutral_sprint=True))
                    walk_args = {"walk_height": height}
                    validate = partial(check_surface_coast, height)
                elif passage_coast is not None:
                    validate = check_passage_stop
                    walk_args = {**walk_args, "request_sprint_stop": True, "on_transport_send": submit_passage_stop}
                else:
                    validate = partial(check_cruise_step, corridor=corridor, neutral_sprint=True)
                try:
                    tick = await send_contact_input(send_input, (0., 0.), validate_step=validate, **walk_args,
                                                    supported_height=path_walk is not None)
                except (Exception, asyncio.CancelledError):
                    if stop_tick is not None and checked[0] != checked[1] and can_release_input():
                        require_ground_release_since(stop_tick)
                    raise
                recovered_sprint = marker
                remaining -= 1
                release_input = True
                if mixed_surface or path_walk is not None:
                    release_ground_step = None
                    release_walk_height = partial(mixed_surface_height, corridor) if path_walk is None else path_walk
                elif passage_coast is not None:
                    release_ground_step = passage_coast
                    release_walk_height = walk_args.get("walk_height")
                else:
                    release_ground_step = partial(check_cruise_coast, corridor=corridor)
                    release_walk_height = None
                try:
                    async with asyncio.timeout(_SPRINT_RESET_TIMEOUT):
                        # Keep the usual input cadence even if the reset arrives during send.
                        await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                        while can_wait():
                            wake.clear()
                            # A reset can wake this task just before an impulse or a pose change.
                            if self._prediction_pose_revision != pose_revision:
                                raise _StraightWalkUnsafe
                            if passage_coast is not None and not current_passage_stop():
                                raise _StraightWalkUnsafe
                            if path_walk is not None and (active_plan is not plan
                                    or path_pose != self._unreported_ground_pose(blocks) or not unreported_contact()):
                                raise _StraightWalkUnsafe
                            reset = self._observed_walk_speed_at
                            if (reset is not None and reset[1] == marker[1]
                                    and reset[0] > marker[0] and matches_release(reset[0])
                                    and self._standard_ground_motion(blocks)):
                                return
                            await wake.wait()
                except TimeoutError:
                    if can_wait():
                        raise _StraightWalkUnsafe from None
            finally:
                self._sprint_reset_walk_tick = None
                self._navigation_wake = previous_wake

        def route_allows_parkour():
            return graph.allow_parkour and (active_plan is None or not active_plan.edits)

        ordinary_departure = partial(self._navigation_ordinary_start, blocks)

        def supported_drop_departure(source, landing):
            """Bind the same released local stance for any ordinary one-step drop."""
            start = self._navigation_supported_drop_start(blocks, source, landing)
            if release_input or start is None:
                return None
            stamp = (self._unreported_ground_pose(blocks), self._dimension_epoch,
                     self._input_origin_revision, blocks._navigation_revision)

            def current():
                if (release_input or stamp != (
                        self._unreported_ground_pose(blocks), self._dimension_epoch,
                        self._input_origin_revision, blocks._navigation_revision)):
                    return None
                actual = self._navigation_supported_drop_start(blocks, source, landing)
                return start if actual == start else None

            return current

        unresolved_descent_edges = deque(maxlen=2)
        recovery_handoff_used = False
        certified_handoff = None

        def unresolved_descent_cycle(source, destination, status, *, live_departure):
            if (status is not None or not live_departure or not ordinary_land
                    or not isinstance(goal, FootGoal) or rules.max_digs != 0 or rules.max_placements != 0
                    or rules.allow_open_doors or rules.open_passages or rules.pressure_passages
                    or active_plan is None or active_plan.status != "found" or active_plan.edits or active_plan.passages
                    or proof_handoffs or terrain_prefix or source[1] - destination[1] != 1
                    or max(abs(source[0] - destination[0]), abs(source[2] - destination[2])) != 1
                    or graph.uses_tread(source, destination) or graph.uses_traversal(source, destination)
                    or ordinary_departure() is not None
                    or graph.edge(source, destination, allow_ordinary=False) is not False):
                return None
            pose = self._unreported_ground_pose(blocks)
            if pose is None:
                unresolved_descent_edges.clear()
                return None
            evidence = (graph.origin, graph.allow_gap, graph.allow_short_descent,
                        graph.allow_parkour, search_capabilities(), pose)
            if any(previous != evidence or not blocks._navigation_terrain_current(reads)
                   for _, previous, reads in unresolved_descent_edges):
                unresolved_descent_edges.clear()
            attempt = source, destination
            prior = unresolved_descent_edges[-2] if len(unresolved_descent_edges) >= 2 else None
            if prior is not None and prior[0] == attempt and unresolved_descent_edges[-1][0] != attempt:
                other, _, other_reads = unresolved_descent_edges[-1]
                other_source = other[0]
                if source[1] == other_source[1] and max(abs(source[0] - other_source[0]),
                                                        abs(source[2] - other_source[2])) <= 1:
                    def current():
                        return (pose == self._unreported_ground_pose(blocks)
                                and evidence[-2] == search_capabilities()
                                and blocks._navigation_terrain_current(prior[2])
                                and blocks._navigation_terrain_current(other_reads))
                    return current
            reads = blocks._new_navigation_terrain_reads()
            # Watch the launch and landing footprint's local collision volume.
            with blocks._track_navigation_terrain(reads):
                for x in range(min(source[0], destination[0]) - 1, max(source[0], destination[0]) + 2):
                    for z in range(min(source[2], destination[2]) - 1, max(source[2], destination[2]) + 2):
                        for y in range(destination[1] - 1, source[1] + 3):
                            blocks.observed_block((x, y, z))
                            blocks.observed_block((x, y, z), layer=1)
            unresolved_descent_edges.append((attempt, evidence, reads))
            return None

        def defer_unresolved_descent(search_graph, source, destination):
            if not unresolved_descent_edges:
                return None
            pose = self._unreported_ground_pose(blocks)
            if pose is None or ordinary_departure() is not None:
                return None
            evidence = (search_graph.origin, search_graph.allow_gap, search_graph.allow_short_descent,
                        search_graph.allow_parkour, search_capabilities(), pose)
            return next((record for record in unresolved_descent_edges
                         if record[0] == (source, destination) and record[1] == evidence
                         and blocks._navigation_terrain_current(record[2])), None)

        def invalidate_walk_leg(source, destination, status, *, live_departure):
            cycle_current = unresolved_descent_cycle(source, destination, status, live_departure=live_departure)
            revision = blocks._navigation_revision
            invalidate("edge_unavailable")
            if cycle_current is not None:
                ended = interrupted()
                if ended is not None:
                    return ended
                if (remaining > 0 and expanded < rules.max_expansions
                        and revision == blocks._navigation_revision and cycle_current()):
                    return outcome("unknown")
            return None

        def traversal_leg(source, destination):
            if (not graph.uses_traversal(source, destination) or graph.is_door(source) or graph.is_door(destination)
                    or any(plate in (source, destination) for plate, _ in rules.pressure_passages)):
                return False
            if self._foot_cell(self._input_position) != source:
                return graph.traversal_edge(source, destination) is True
            height = tread_contact(traversal=True)
            if height is None or height is False:
                return False
            x, _, z = self._input_position
            return graph.traversal_edge(source, destination, feet=(x, height, z)) is True

        def walk_leg(source, destination, *, live_departure=False):
            if source == destination and graph.is_door(source):
                return graph.walk_stance(source)
            traversal = graph.uses_traversal(source, destination)
            if (traversal or graph.uses_tread(source, destination)) and self._foot_cell(self._input_position) == source:
                height = tread_contact(traversal=traversal)
                if height is not None and height is not False:
                    x, _, z = self._input_position
                    return graph.edge(source, destination, tread_origin=(x, height, z))
            if (graph.ascent_jump_boost and destination[1] > source[1]
                    and self._foot_cell(self._input_position) == source):
                return graph.edge(source, destination, ascent_start=self._navigation_ascent_start(graph.ascent_jump_boost))
            ordinary = graph.edge(
                source, destination, ordinary_start=ordinary_departure if live_departure else None,
                allow_parkour=route_allows_parkour(),
            )
            if (ordinary is None and live_departure and ordinary_land
                    and graph.edge(source, destination, allow_ordinary=False) is False):
                # Revalidate the live dry launch instead of using the old spawn
                # report or the fictional centered start used for future edges.
                launch = self._navigation_supported_drop_start(blocks, source, destination)
                if launch is not None:
                    edge = graph.ordinary_edge(source, destination, start=launch)
                    if isinstance(edge, _OrdinaryEdge) and edge.kind == "drop":
                        return True
            if ordinary is not True and parkour_chain(source, destination) is not None:
                return True
            return ordinary

        def parkour_chain(source, destination):
            if (not route_allows_parkour() or source[1] != destination[1]
                    or abs(source[0] - destination[0]) + abs(source[2] - destination[2]) <= 1):
                return None
            return (graph.parkour_chains(source, expired, adaptive=False, destination=destination).get(destination)
                    or graph.parkour_chains(source, expired, destination=destination).get(destination))

        def check_door_step(origin, proposal, source, destination, *, neutral_sprint=False):
            ordinary = neutral_sprint_motion() if neutral_sprint else self._standard_ground_motion(blocks)
            if (self._observed_ground is False or not ordinary
                    or walk_leg(source, destination) is not True):
                raise _StraightWalkUnsafe
            if carpet_leg(source, destination):
                cells = (source, destination)
                if (abs(origin[1] - carpet_height(cells, origin[0], origin[2])) > .001
                        or abs(proposal[1] - carpet_height(cells, proposal[0], proposal[2])) > .001):
                    raise _StraightWalkUnsafe
            elif proposal[1] != origin[1] or not self._at_standing_height(source[1]):
                raise _StraightWalkUnsafe
            # A neutral input keeps coasting along this vector after the proposed step.
            end = tuple(a + (b - a) / (1 - _GROUND_FRICTION) for a, b in zip(origin, proposal))
            if any(min(origin[i], end[i]) - _PLAYER_HALF_WIDTH < min(source[i], destination[i])
                   or max(origin[i], end[i]) + _PLAYER_HALF_WIDTH > max(source[i], destination[i]) + 1
                   for i in (0, 2)):
                raise _StraightWalkUnsafe
            for cell in (source, destination):
                if graph.is_door(cell):
                    check_door_panel(cell, origin, end)
                    if graph.passage_click_allowed(cell) and cell not in opened_passages:
                        state = _read_passage(blocks, cell)
                        if state is not None and state.opened:
                            shared_passages[cell] = (state,)
                            deferred_shared_passages.add(cell)
                    check_passage_actors((cell,), origin, end)

        def check_door_panel(cell, origin, end):
            panel = blocks._open_door_panel(cell)
            if not isinstance(panel, tuple):
                raise _StraightWalkUnsafe
            axis, low_side = panel
            along = 2 - axis
            low = cell[along] - _PLAYER_HALF_WIDTH
            high = cell[along] + 1 + _PLAYER_HALF_WIDTH
            a, b = origin[along], end[along]
            if max(a, b) <= low or min(a, b) >= high:
                return
            enter, leave = (0, 1) if a == b else sorted(((low - a) / (b - a), (high - a) / (b - a)))
            x0 = origin[axis] + (end[axis] - origin[axis]) * max(0, enter)
            x1 = origin[axis] + (end[axis] - origin[axis]) * min(1, leave)
            clear = (min(x0, x1) >= cell[axis] + _DOOR_PANEL_INSET if low_side
                     else max(x0, x1) <= cell[axis] + 1 - _DOOR_PANEL_INSET)
            if not clear:
                raise _StraightWalkUnsafe

        def stance_failure(clear: bool | None, target: bool | None = True):
            if target is False or clear is False:
                return "unreachable"
            if target is None or clear is None:
                return "unknown"
            return None

        def dimension_is_current():
            return not self._changing_dimension and blocks.dimension_id == dimension and self._dimension_epoch == epoch

        def expired():
            return timeout.expired() or (deadline is not None and loop.time() >= deadline)

        visibility_budget = _VisibilityScanBudget(rules.max_expansions, expired)

        def visibility_standing():
            return ladder_has_footing(self._input_position) or self._navigation_visibility_standing()

        def search_rules():
            if digs or placements or shared_passages:
                return replace(rules, max_digs=None if rules.max_digs is None else rules.max_digs - digs,
                               max_placements=None if rules.max_placements is None else rules.max_placements - placements,
                               open_passages=tuple(cell for cell in rules.open_passages if cell not in shared_passages))
            return rules

        def water_entry_fits(shore):
            reserve = _WATER_MIN_TICKS
            if isinstance(shore, _WadingShore):
                shallow = shore.depths.count(1) + shore.depths.count(2)
                reserve = 80 + 9 * shallow + 5 * shore.depths.count(3)
            return remaining >= reserve and (deadline is None or loop.time() + reserve * .05 <= deadline)

        def resolve_search_goal(target, *, track_terrain=False):
            if near_anchor is not None:
                return _StandingNearState(target, point=near_anchor(), clearance=near_clearance)
            if follow_wake is not None:
                return _FollowNearState(target, point=self._navigation_entity_feet(target, instances))
            return self._navigation_goal(blocks, target, instances, visibility_budget=visibility_budget,
                                         track_terrain=track_terrain)

        def search_capabilities():
            return (self._sprint_key, self._sneaking, self._standard_ground_motion(blocks),
                    self._navigation_ascent_boost(blocks), self._water_ready() if rules.allow_swimming else None)

        def edit_observations(current_goal, resources):
            targets = current_goal.moving_points()
            boost = self._navigation_ascent_boost(blocks)
            return targets, resources.snapshot, search_capabilities(), self._navigation_ascent_start(boost)

        def placement_evidence_current(checked, boxes):
            return all(_placement_blocked(position, boxes) == occupied for position, occupied in checked)

        def edit_proof_current(proof, current_goal, resources):
            if (proof is None or not blocks._navigation_terrain_current(proof[0])
                    or proof[1] != edit_observations(current_goal, resources)):
                return False
            checked = proof[2]
            return not checked or placement_evidence_current(checked, tuple(self._navigation_placement_boxes(blocks)))

        def same_search_matches(before, after, window, cell, start_eye, *, edge_pose, across_windows=False,
                                editable=False):
            if before.moving_points() == after.moving_points():
                return True
            if near_anchor is not None:
                return False
            x, _, z = window.origin
            radius = window.rules.search_radius
            bounds = (None if across_windows else (x - radius, x + radius), (window._min_y, window._max_y),
                      None if across_windows else (z - radius, z + radius))
            end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS
            actual_feet = window._goal_feet(cell, start_eye, edge_pose=edge_pose) if start_eye is not None else None
            tread_height = None
            if window._fractional_feet:
                # An unconfirmed edit or opening can change the available heights under the same cell.
                tread_height = ((lambda _: None) if editable or window.rules.allow_open_doors or window.rules.open_passages
                                else window._observed_goal_tread_height)
            return before.same_moving_matches(
                after, bounds, lambda: perf_counter_ns() >= end or expired(),
                start_feet=(cell, actual_feet) if actual_feet is not None else None, tread_height=tread_height,
            )

        def search_steps(current, current_goal, start_eye, planning_graph, resources, placement_occupied, *,
                         entry_edge=None, offset_tread=False, origins=None, ignore_permissions=False, resume=(),
                         accept_terrain=None, should_pause=None):
            nonlocal certified_handoff, detour_proof_used
            before = expanded
            used_deferrals = []
            can_dig, place_count, materials = resources.plan_inputs(ignore_permissions=ignore_permissions)
            can_place = place_count > 0 or bool(materials)
            can_edit = can_dig is not None or can_place
            preferred = tuple(handoff.stance for handoff in resume) if remaining > 0 else ()
            ascent_start = self._navigation_ascent_start(planning_graph.ascent_jump_boost)
            ordinary_start = ordinary_departure if self._foot_cell(self._input_position) == current else None
            follow_partial = [] if follow_wake is not None and not ignore_permissions else None

            def plan_from_current(*, handoffs=None, preferred_handoffs=(), allow_edits=True, require_edit=True,
                                  detour=False):
                nonlocal expanded
                skipped_water = False

                def filter_water(shore):
                    nonlocal skipped_water
                    fits = water_entry_fits(shore)
                    skipped_water |= not fits
                    return fits

                def probe_deferral(search_graph, source, destination):
                    record = defer_unresolved_descent(search_graph, source, destination)
                    if record is None:
                        return False
                    if not any(record is saved for saved in used_deferrals):
                        used_deferrals.append(record)
                    return True

                def run_plan(out_handoffs, *, defer=True):
                    nonlocal expanded
                    used_deferrals.clear()
                    already_expanded = expanded
                    steps = planning_graph._plan_steps(
                        current, current_goal, limit=None if legacy else rules.max_expansions - expanded,
                        used_ascents=used_ascents, expired=None if legacy else expired, start_eye=start_eye,
                        entry_edge=entry_edge, offset_tread=offset_tread, ordinary_start=ordinary_start,
                        ascent_start=ascent_start, start_visibility_standing=visibility_standing,
                        dry_flat_stance=dry_cruise_stance if planning_graph.allow_gap else None,
                        window_origins=origins, can_dig=can_dig if allow_edits else None,
                        place_count=place_count if allow_edits else 0,
                        placement_materials=materials if allow_edits else (),
                        placement_boxes=placement_occupied if allow_edits and can_place else (),
                        handoffs=out_handoffs, preferred_handoffs=preferred_handoffs, require_edit=require_edit,
                        detour=detour,
                        accept_terrain=accept_terrain if out_handoffs is None else None,
                        should_pause=should_pause,
                        follow_partial=follow_partial if out_handoffs is None else None,
                        defer_walk_edge=probe_deferral if defer and unresolved_descent_edges else None,
                    )
                    with closing(steps):
                        while True:
                            try:
                                progress = next(steps)
                            except StopIteration as done:
                                plan = done.value
                                expanded = already_expanded + plan.expanded
                                return plan
                            expanded = already_expanded + progress
                            yield expanded

                previous_filter = planning_graph._water_entry_filter
                planning_graph._water_entry_filter = filter_water if planning_graph.allow_water else None
                try:
                    plan = yield from run_plan(handoffs)
                    if (used_deferrals and plan.status in ("unknown", "unreachable", "range_limited")
                            and not expired() and expanded < rules.max_expansions):
                        # An advisory deferral cannot establish impossibility or hide the existing
                        # bounded retry when no checked alternate was found.
                        if handoffs is not None:
                            handoffs.clear()
                        plan = yield from run_plan(handoffs, defer=False)
                finally:
                    planning_graph._water_entry_filter = previous_filter
                if skipped_water and plan.status not in ("found", "partial", "budget"):
                    # Prove that the missing route was a budget issue using the
                    # same expansion and time allowance as the filtered search.
                    available = yield from run_plan(None if handoffs is None else [])
                    if available.status == "found":
                        return replace(available, status="budget", nodes=(), matches=(), cost=None,
                                       edits=(), passages=())
                    if available.status in ("budget", "unknown"):
                        return available
                return plan

            expected_eye = None
            handoffs = []
            plan = None
            if preferred:
                plan = yield from plan_from_current(handoffs=handoffs, preferred_handoffs=preferred,
                                                    allow_edits=False, require_edit=False,
                                                    detour=bool(resume and resume[0].detour))
            if (confirmed_window_edit and can_edit and not ignore_permissions and remaining > 0
                    and (plan is None or plan.status not in ("found", "budget"))):
                # Another observed exit may reach the goal without another edit.
                plan = yield from plan_from_current(handoffs=handoffs, allow_edits=False, require_edit=False)
            if plan is None or plan.status not in ("found", "budget"):
                plan = yield from plan_from_current()
            if (plan.status == "range_limited" and local_windows and origins is window_origins
                    and not ignore_permissions and not detour_proof_used and remaining > 0 and expanded < rules.max_expansions and not expired()
                    and isinstance(current_goal.goal, FootGoal) and not can_edit
                    and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages
                             or rules.allow_swimming)):
                # range_limited proves at least one usable clipped edge. Try
                # one complete verified detour using the remaining allowance.
                detour_proof_used = True
                proof = yield from plan_from_current(handoffs=handoffs, allow_edits=False,
                                                     require_edit=False, detour=True)
                if proof.status in ("found", "budget"):
                    plan = proof
            if preferred and can_edit and plan.status not in ("found", "budget"):
                proof = yield from plan_from_current(handoffs=handoffs, preferred_handoffs=preferred, require_edit=False)
                if proof.status in ("found", "budget"):
                    plan = proof
            if (local_windows and remaining > 0 and can_edit
                    and plan.status not in ("found", "partial", "budget")):
                proof = yield from plan_from_current(handoffs=handoffs)
                if proof.status in ("found", "budget", "unknown"):
                    plan = proof
            if handoffs and handoffs[0].before_edit:
                # The proven suffix authorizes movement only to the next window center.
                waypoint = handoffs[0]
                nodes = plan.nodes[:-waypoint.remaining_nodes]
                plan = replace(plan, status="partial", nodes=nodes, cost=waypoint.prefix_cost, matches=(), edits=(),
                               passages=tuple(action for action in plan.passages if action.position in nodes))
            elif handoffs and plan.edits:
                stance = plan.edits[0].stance
                x, y, z = stance
                expected_eye = (start_eye if stance == current and start_eye is not None
                                else (x + 0.5, y + 1.62, z + 0.5))
            # Publish the call's permissions, including other dimensions. Searches
            # account for spent edits separately, for the lifetime of this action.
            plan = replace(plan, rules=plan_rules, expanded=expanded - before)
            if used_deferrals and plan.status == "found" and not (plan.edits or plan.passages):
                for source, destination in pairwise(plan.nodes):
                    if (source[1] - destination[1] == 1
                            and abs(source[0] - destination[0]) + abs(source[2] - destination[2]) == 1
                            and planning_graph.edge(source, destination, allow_ordinary=False) is True):
                        certified_handoff = plan, (source, destination), tuple(used_deferrals)
                        break
            approach = (replace(follow_partial[0], rules=plan_rules, expanded=plan.expanded)
                        if follow_partial and plan.status in ("unknown", "unreachable", "range_limited") else None)
            return plan, expected_eye, tuple(handoffs), approach

        async def search_live(current, current_goal, start_eye, bounds, resources, *, staged_window=None, **options):
            nonlocal graph, calibrated, release_input
            if staged_window is None:
                # All replans use current abilities and keep the original vertical bounds.
                planning_graph = self._navigation_graph(blocks, start, bounds, legacy=legacy, ordinary_land=ordinary_land)
                planning_graph.origin = graph.origin
                origins = window_origins
            else:
                planning_graph = staged_window
                origins = window_origins | {planning_graph.origin}
            planning_graph.shared_passages = shared_passages
            terrain_reads = blocks._new_navigation_terrain_reads()
            ignore_permissions = options.get("ignore_permissions", False)
            checked_placements: dict[Cell, bool] = {}
            placement_boxes = None

            def placement_occupied(position):
                nonlocal placement_boxes
                if position not in checked_placements:
                    if placement_boxes is None:
                        # Dry routes and dig-only searches need no placement occupancy snapshot.
                        placement_boxes = tuple(self._navigation_placement_boxes(blocks))
                    checked_placements[position] = _placement_blocked(position, placement_boxes)
                return checked_placements[position]

            with blocks._track_navigation_terrain(terrain_reads):
                current_goal = resolve_search_goal(current_goal.goal, track_terrain=options.get("accept_terrain") is not None)
                observations = edit_observations(current_goal, resources) if edits_enabled else None

            def pose_stamp():
                return (self._pose_generation, self._input_position, self._velocity, self._observed_ground,
                        self._teleport_pending, self._ordinary_prediction_pose(), self._jump_floor_y,
                        self._movement_speed, visibility_standing(), search_capabilities())

            def finish(answer, latest_goal):
                nonlocal graph, calibrated, follow_search
                plan, expected_eye, handoffs, approach = answer
                if latest_goal.moving_points() != points and follow_wake is not None and plan.status != "found":
                    return None
                if latest_goal.moving_points() != points and plan.status == "partial":
                    distance = planning_graph._window_metric(latest_goal)
                    if distance is None or distance(plan.endpoint) >= distance(planning_graph.origin):
                        return None
                if staged_window is None:
                    graph = planning_graph
                    graph.rules = rules
                    calibrated = graph.allow_gap
                    if follow_wake is not None and not ignore_permissions:
                        follow_search = plan.status, latest_goal.point, terrain_reads, approach
                proof = (terrain_reads, observations, tuple(checked_placements.items())) if edits_enabled else None
                return plan, proof, expected_eye, handoffs

            pose = pose_stamp()
            points = current_goal.moving_points()
            latest_goal = current_goal
            editable = any(resources.plan_inputs(ignore_permissions=ignore_permissions))
            across_windows = local_windows and (editable or (options.get("resume") and remaining > 0))
            slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS
            steps = search_steps(current, current_goal, start_eye, planning_graph, resources, placement_occupied,
                                 origins=origins, should_pause=None if legacy else lambda: perf_counter_ns() >= slice_end,
                                 **options)
            with closing(steps):
                while True:
                    try:
                        with blocks._track_navigation_terrain(terrain_reads), blocks._cache_navigation_blocks():
                            next(steps)
                    except StopIteration as done:
                        return finish(done.value, latest_goal)
                    # A staged window does not replace the live route. Its certified coast still owns release.
                    if release_input and staged_window is None:
                        if await release(planning=True):
                            release_input = False
                        if (result := interrupted()) is not None:
                            raise _WalkInterrupted(result)
                    await asyncio.sleep(0)
                    if (result := interrupted()) is not None:
                        raise _WalkInterrupted(result)
                    if self._input_position is None or not self._ray_pose_current:
                        raise _WalkInterrupted(abandon("unknown", "position_changed"))
                    if not blocks._navigation_terrain_current(terrain_reads) or pose_stamp() != pose:
                        return None
                    if points:
                        updated_goal = resolve_search_goal(current_goal.goal)
                        if updated_goal.moving_points() != latest_goal.moving_points():
                            with blocks._track_navigation_terrain(terrain_reads):
                                if not same_search_matches(
                                        current_goal, updated_goal, planning_graph, current, start_eye,
                                        edge_pose=options.get("entry_edge") is not None, across_windows=across_windows,
                                        editable=editable):
                                    return None
                        latest_goal = updated_goal
                    if (edits_enabled and edit_observations(latest_goal, edit_resources(bounds, None))[1:]
                            != observations[1:]):
                        return None
                    if checked_placements:
                        boxes = tuple(self._navigation_placement_boxes(blocks))
                        if (boxes != placement_boxes
                                and not placement_evidence_current(checked_placements.items(), boxes)):
                            return None
                        placement_boxes = boxes
                    slice_end = perf_counter_ns() + _NAVIGATION_SEARCH_SLICE_NS

        def terrain_coverage(frontier, *, start_confirmed):
            fx, fy, fz = (axis >> 4 for axis in frontier.nodes[-1])
            announced = any(blocks._requestable_column(tuple(axis << 4 for axis in section)) is not None
                            for section in frontier.sections)
            # An observed section may be air even when the starting footprint still lacks known support.
            approach = ((start_confirmed or len(frontier.nodes) > 1)
                        and blocks._navigation_section_observed((fx, fy, fz))
                        and any((sx, sz) != (fx, fz) and not blocks.column_coverage((sx, sz)).announced
                                for sx, _, sz in frontier.sections))
            return announced, approach and not frontier.observation_only

        def interrupted(*, check_deadline=True):
            if self._server_disconnected:
                self._raise_server_disconnected()
            if follow_wake is not None:
                self._require_follow_reader()
                if self._closing:
                    return outcome("stopped")
            if not dimension_is_current():
                return abandon("unknown", "dimension_changed")
            if self._stop_requested:
                return outcome("stopped")
            if (self._navigation_ground_speed is not None
                    and not self._navigation_speed_walk_current(self._navigation_ground_speed)):
                return abandon("unknown", "position_changed")
            if self._unconfirmed_ground_release_tick is not None:
                status = "budget" if remaining <= 0 or (check_deadline and expired()) else "unknown"
                invalidate("input_release_unconfirmed")
                return outcome(status, reason="input_release_unconfirmed")
            if near_anchor is not None and near_anchor() is None:
                return abandon("unknown", "goal_unmatched")
            if follow_wake is not None and self._navigation_entity_feet(goal, instances) is None:
                return abandon("unknown", "goal_unmatched")
            self._require_ground_input()
            if check_deadline and expired():
                return passage_timeout_outcome()
            return None

        def parked_status():
            result = interrupted(check_deadline=False)
            if result is not None:
                return result
            position = self._input_position
            if position is None or not self._ray_pose_current or not all(map(math.isfinite, position)):
                return abandon("unknown", "position_changed")
            cell = self._foot_cell(position)
            on_carpet = graph.carpet_walking and blocks._walking_carpet(cell)
            traversal = self._navigation_traversal_pose(graph, cell)
            if traversal or graph.tread_kind(cell) is not None:
                footing = tread_contact(traversal=traversal)
                if footing is None:
                    return abandon("unknown", "stance_unavailable")
                standing = stance = footing is not False
                edge_pose = traversal and self._navigation_offset_tread(graph, cell)
            else:
                stance, edge_pose = self._navigation_walk_stance(graph, cell)
                standing = (self._idle_contact_at(blocks, cell[1]) is not None
                            or path_has_footing(cell[1]) or carpet_has_footing(cell)
                            or self._navigation_start_is_standing(blocks, cell, grass_path_walking, carpet=on_carpet))
                if (follow_wait is not None and stance is True and standing and not edge_pose and not on_carpet
                        and not at_center(cell, position[0], position[2])):
                    x, eye_y, z = position
                    feet = x, eye_y - 1.62, z
                    with blocks._track_navigation_terrain(follow_wait[3]):
                        if blocks._level_walk_clearance(feet, feet) is not True:
                            return abandon("unknown", "stance_unavailable")
            if (not graph.in_bounds(cell) or not (ladder_has_footing(position) or standing)
                    or (not edge_pose and follow_wait is None and not at_center(cell, position[0], position[2]))
                    or horizontal_speed() >= _REST_SPEED
                    or self._teleport_pending is not None or self._jump_floor_y is not None):
                reason = "position_changed"
            elif stance is None:
                return abandon("unknown", "stance_unavailable")
            elif not stance:
                reason = "stance_unavailable"
            elif graph.check_goal(resolve_search_goal(goal), cell, eye=position, edge_pose=edge_pose)[0] is not True:
                reason = "goal_unmatched"
            else:
                reason = None
            if follow_wait is not None and reason == "goal_unmatched":
                failure, target, held_position, reads = follow_wait
                if (self._navigation_entity_feet(goal, instances) == target and position == held_position
                        and blocks._navigation_terrain_current(reads)):
                    return outcome(failure) if expired() else None
            if expired():
                return outcome("reached", cell) if reason is None else outcome("budget")
            return reason

        async def park_outside(search, cell):
            nonlocal parked, follow_wait, active_plan, aimed_cell
            if release_input or horizontal_speed() >= _REST_SPEED:
                await release_at_arrival(cell)
            if remaining <= 0 or expanded >= rules.max_expansions:
                return outcome("budget")
            if (result := interrupted()) is not None:
                return result
            failure, target, reads = search[:3]
            follow_wait = failure, target, self._input_position, reads
            active_plan = aimed_cell = None
            parked = True
            return None

        def check_follow_target():
            if ((near_anchor is not None and near_anchor() is None)
                    or (follow_wake is not None and instances[goal.entity_id] is None)):
                raise _FollowTargetLost

        bound_target = (instances.get(original_goal.entity_id)
                        if isinstance(original_goal, EntityNearGoal) and near_anchor is None
                        and (follow_wake is not None or original_goal._checks_identity) else None)

        def check_navigation_direction():
            entities = self._entities
            target = None if entities is None else entities._navigation_target(
                original_goal.entity_id, exclude_dead=True, expected_actor_type=original_goal.expected_actor_type,
                expected_player_uuid=original_goal.expected_player_uuid,
            )
            if target is None or target[0] is not bound_target:
                raise _FollowTargetLost

        # Check the bound identity at packet submission while allowing neutral release.
        target_check = check_navigation_direction if bound_target is not None else None
        send_input = (partial(self._send_input, before_send=check_follow_target, before_direction_submit=target_check)
                      if near_anchor is not None or follow_wake is not None or target_check is not None else self._send_input)

        def unreported_contact():
            stamp = self._unreported_ground_pose(blocks)
            return stamp is not None and ((ground_contact_pose == stamp and ground_contact_position is self._input_position)
                                          or self._settled_unreported_ground_origin())

        def tread_contact(*, traversal=False):
            return self._navigation_tread_footing(graph, predicted=unreported_contact(), traversal=traversal)

        async def send_traversal_input(sender, directions, *, validate_step=None, on_transport_send=None, **args):
            nonlocal release_input
            proof = submitted = None
            directional = any(directions)

            def prove(origin, proposal):
                nonlocal proof
                if validate_step is not None:
                    validate_step(origin, proposal)
                proof = origin, proposal, blocks._navigation_revision, self._ground_speed_pose(), self._movement_speed

            def commit(tick):
                nonlocal submitted, release_input
                origin, proposal, revision, pose, speed = proof
                current_pose = self._ground_speed_pose()
                if (self._input_position is not origin or not dimension_is_current()
                        or self._movement_speed != speed or (directional and self._stop_requested)
                        or (pose != current_pose and not self._ground_speed_pose_matches(pose, current_pose))):
                    raise _StraightWalkUnsafe
                if directional:
                    check_follow_target()
                if revision != blocks._navigation_revision:
                    feet = origin[0], origin[1] - 1.62, origin[2]
                    height = traversal_sweep(blocks, feet, proposal[::2], end_height=proposal[1] - 1.62, axis_orders=True)
                    if height is None or height is False:
                        raise _StraightWalkUnsafe
                    if validate_step is not None:
                        validate_step(origin, proposal)
                if on_transport_send is not None:
                    on_transport_send(tick)
                if origin != proposal or directional:
                    submitted = tick, self._pose_generation, self._teleport_pending
                    release_input |= directional

            try:
                return await send_contact_input(sender, directions, validate_step=prove, supported_height=True,
                                                on_transport_send=commit, **args)
            except (Exception, asyncio.CancelledError):
                if (submitted is not None and can_release_input()
                        and submitted[1:] == (self._pose_generation, self._teleport_pending)):
                    require_ground_release_since(submitted[0])
                raise

        async def send_contact_input(sender, directions, *, validate_step=None, supported_height=False,
                                     contact_sweep=None, contact_cruise=None, **args):
            nonlocal ground_contact_pose, ground_contact_position, release_input, release_ground_step
            # Speed selects the next input model. Contact follows the submitted sweep.
            stamp = self._unreported_ground_pose(blocks)
            contact = self._idle_contact_at(blocks) if ordinary_land else None
            if contact_cruise is not None and contact is None:
                raise _StraightWalkUnsafe
            if (contact is not None and contact_sweep is None
                    and (supported_height or args.get("walk_height") is not None)):
                raise _StraightWalkUnsafe
            if (stamp is None and contact is None) or not ordinary_land:
                return await sender(False, move_vector=directions, validate_step=validate_step, **args)
            origin = self._input_position
            trusted = unreported_contact()
            supported = None
            revision = blocks._navigation_revision
            check_support = contact_cruise or contact_sweep or check_level_coast

            def check_contact(before, proposal):
                nonlocal supported
                if validate_step is not None:
                    validate_step(before, proposal)
                if contact is not None:
                    if before is not contact.position:
                        raise _StraightWalkUnsafe
                    check_support(before, proposal)
                    supported = proposal
                    return
                if trusted and before is origin:
                    level = self._foot_cell(before)[1]
                    path_plane = (lowered_path_plane(level, before[1]) and grass_path_walking()
                                  and all(blocks._dry_grass_path_stance(cell) is True for cell in _walking_sweep(
                                      level, before[0], before[2], proposal[0] - before[0], proposal[2] - before[2])))
                    if supported_height or (before[1] == proposal[1] and (path_plane or blocks._level_walk_clearance(
                            (before[0], before[1] - 1.62, before[2]),
                            (proposal[0], proposal[1] - 1.62, proposal[2])) is True)):
                        supported = proposal

            if contact is None:
                tick = await sender(False, move_vector=directions, validate_step=check_contact, **args)
            else:
                submitted_tick = None
                directional = max(map(abs, directions)) > .01
                sent_pose = self._pose_generation, self._teleport_pending
                transferred = False
                mark_transport = args.pop("on_transport_send", None)

                def mark_contact_submission(tick):
                    nonlocal submitted_tick, release_input, release_ground_step, revision
                    if not self._idle_contact_current(contact) or self._input_position is not origin:
                        raise _StraightWalkUnsafe
                    if contact_cruise is not None and directional:
                        if (result := interrupted()) is not None:
                            raise _WalkInterrupted(result)
                    if revision != blocks._navigation_revision:
                        check_support(origin, supported)
                        revision = blocks._navigation_revision
                    if mark_transport is not None:
                        mark_transport(tick)
                    if supported != origin or directional:
                        submitted_tick = tick
                        release_input = True
                        if contact_cruise is not None:
                            release_ground_step = contact_cruise

                try:
                    args["predict_grounded"] = True
                    tick = await sender(False, move_vector=directions, validate_step=check_contact,
                                        on_transport_send=mark_contact_submission, **args)
                    if self._position_sequence != contact.sequence:
                        if contact_cruise is not None and directional and submitted_tick is not None:
                            # A grounded correction covering this direction can take over while still moving.
                            grounding = self._server_grounding
                            transferred = (grounding is not None and grounding[0] >= submitted_tick and grounding[1]
                                           and grounding[2] is self.position is self._input_position
                                           and self._position_sequence != self._external_motion_position_sequence)
                        return tick
                    if supported is not self._input_position or not self._idle_contact_current(contact):
                        raise _StraightWalkUnsafe
                    if revision != blocks._navigation_revision:
                        check_support(origin, supported)
                    self._transfer_idle_contact(contact, supported)
                    transferred = self._idle_fall_contact is not None
                except (Exception, asyncio.CancelledError):
                    if (contact_cruise is None and submitted_tick is not None
                            and sent_pose == (self._pose_generation, self._teleport_pending)
                            and can_release_input() and (directional or self._idle_contact_current(contact))):
                        require_ground_release_since(submitted_tick + int(directional))
                    if self._idle_fall_contact is contact and submitted_tick is not None:
                        self._idle_fall_contact = None
                    raise
                finally:
                    if (contact_cruise is not None and not transferred and submitted_tick is not None
                            and sent_pose == (self._pose_generation, self._teleport_pending) and can_release_input()):
                        # A direction already handed to the transport needs a later release report.
                        require_ground_release_since(submitted_tick + int(directional))
            if contact is None and supported is self._input_position and stamp == self._unreported_ground_pose(blocks):
                ground_contact_pose, ground_contact_position = stamp, supported
            return tick

        def mark_walkoff_submission(tick):
            nonlocal release_input, unsettled_walkoff
            release_input = True
            unsettled_walkoff = (tick, self._pose_generation, self._teleport_pending)

        def require_ground_release_since(tick):
            pending = self._unconfirmed_ground_release_tick
            if pending is not None and pending >= tick:
                return
            grounding = self._server_grounding
            if (self._position_sequence == self._external_motion_position_sequence
                    or grounding is None or grounding[2] is not self.position
                    or not _ground_release_confirmed(grounding, tick)):
                self._unconfirmed_ground_release_tick = tick

        async def send_ground_frame(directions, walk_args, validate, slot_ns, *, bypass=False, passage_validate=None,
                                    track_walk=False, contact_cruise=None):
            nonlocal last_ground_release, path_frames, release_input
            # Centering can leave roundoff in an otherwise neutral direction vector.
            release_pose = None
            if (validate is not None and self._teleport_pending is None and not (self._sprint_key or self._sneaking)
                    and max(map(abs, directions)) <= 1e-12):
                release_pose = gap_prediction_stamp()
            height = walk_args.get("walk_height")
            checked_path = height is not None and height is path_walk_height
            checked_carpet = height is not None and height is carpet_walk_height and validate is not None
            contact_input = not walk_args or checked_path or checked_carpet
            path_pose = self._unreported_ground_pose(blocks) if checked_path else None
            plan = active_plan
            carpet_submission = None
            walk_submission = None
            track_walk = track_walk and max(map(abs, directions)) > .01
            runout_proof = None
            retention = _ICE_RETENTION if walk_args.get("ice_cruise") else _GROUND_FRICTION

            def mark_carpet_submission(tick):
                nonlocal carpet_submission, release_input, release_walk_height
                carpet_submission = tick, self._pose_generation, self._teleport_pending
                release_input = True
                release_walk_height = height

            def check_step(origin, proposal):
                nonlocal slot_ns, runout_proof
                if validate is not None:
                    validate(origin, proposal)
                if slot_ns is not None and perf_counter_ns() - slot_ns >= TICK_PERIOD_NS:
                    # Validation ran past the slot. Start a new grid at this frame.
                    if (result := interrupted()) is not None:
                        raise _WalkInterrupted(result)
                    slot_ns = perf_counter_ns()
                runout = check_passage_runout(origin, proposal, bypass=bypass)
                if rules.pressure_passages:
                    check_pressure_step(origin, proposal, retention=retention)
                # An observed-air plate cell can change before the transport commits this frame.
                if runout or rules.pressure_passages or passage_validate is not None:
                    runout_proof = origin, proposal, self._ground_speed_pose(), self._movement_speed

            def watch_runout(args):
                if not (track_walk or bypass or has_passage_permissions or passage_validate is not None):
                    return args
                previous = args.get("on_transport_send")

                def mark(tick):
                    nonlocal walk_submission
                    if runout_proof is not None:
                        origin, proposal, pose, speed = runout_proof
                        current_pose = self._ground_speed_pose()
                        if (self._input_position is not origin or self._stop_requested or not dimension_is_current()
                                or self._movement_speed != speed
                                or (pose != current_pose and not self._ground_speed_pose_matches(pose, current_pose))):
                            raise _StraightWalkUnsafe
                        if passage_validate is not None:
                            passage_validate(origin, proposal)
                        if rules.pressure_passages:
                            check_pressure_step(origin, proposal, acquire=False, proposal_tick=tick,
                                                retention=retention, approaching=True)
                        check_passage_runout(origin, proposal, bypass=bypass)
                    if previous is not None:
                        previous(tick)
                    if track_walk:
                        walk_submission = tick, self._pose_generation, self._teleport_pending

                return {**args, "on_transport_send": mark}

            try:
                if not contact_input:
                    tick = await send_input(False, move_vector=directions, **watch_runout(walk_args), validate_step=check_step)
                else:
                    if checked_carpet and max(map(abs, directions)) > .01:
                        walk_args = {**walk_args, "on_transport_send": mark_carpet_submission}
                    tick = await send_contact_input(send_input, directions, **watch_runout(walk_args), validate_step=check_step,
                                                    supported_height=checked_path or checked_carpet,
                                                    contact_cruise=contact_cruise)
            except (Exception, asyncio.CancelledError) as error:
                if (carpet_submission is not None and can_release_input()
                        and carpet_submission[1:] == (self._pose_generation, self._teleport_pending)):
                    # The transport may hold a raised-foot frame that never committed locally.
                    require_ground_release_since(carpet_submission[0])
                if (isinstance(error, asyncio.CancelledError) and walk_submission is not None
                        and can_release_input()
                        and walk_submission[1:] == (self._pose_generation, self._teleport_pending)):
                    # The direction may be on the wire while the predicted move is still uncommitted.
                    release_input = True
                    # Even a stationary report for the direction predates its neutral release.
                    require_ground_release_since(walk_submission[0] + 1)
                raise
            if contact_input:
                if (plan is not None and path_pose is not None and path_pose == self._unreported_ground_pose(blocks)
                        and plan is active_plan and unreported_contact()):
                    strength = max(map(abs, directions))
                    neutral = validate is not None and strength <= 1e-12
                    if neutral or strength > .01:
                        path_frames = (*path_frames[-1:], (tick, plan, path_pose, neutral))
            if release_pose is not None and release_pose == gap_prediction_stamp() and plan is active_plan:
                last_ground_release = tick, release_pose, plan
            return slot_ns

        def can_release_input() -> bool:
            return (self._can_send_input and dimension_is_current() and not self._awaiting_dismount_pose
                    and self._boat_input is None
                    and (self._entities is None or self._entities.vehicle() is None))

        async def release(*, budgeted=False, sneak_changed=False, guard=None, planning=False,
                          follow_budget_exit=False) -> bool:
            nonlocal remaining, release_input, release_walk_height, release_ground_step, release_direct_coast
            nonlocal sprint_start, sprint_corridor, ground_contact_pose, ground_contact_position, release_ice_cruise
            active_sprint, checked_strip = sprint_start, sprint_corridor
            contact_cruise = (release_ground_step if isinstance(release_ground_step, partial)
                              and release_ground_step.func is check_contact_cruise else None)
            if active_sprint is not None:
                self._sprint_key = False
                self._sprint_release_pending |= self._sprinting
                sprint_start = sprint_corridor = None

            def check_sprint_coast(origin, proposal):
                if (self._pose_generation != active_sprint[1]
                        or abs(origin[1] - (checked_strip[0][1] + 1.62)) > .001):
                    raise _StraightWalkUnsafe
                check_cruise_coast(origin, proposal, checked_strip)

            def release_checks(validate, *, retention=_GROUND_FRICTION, recheck=False):
                args = {"validate_step": validate, "track_ground_release": not legacy}
                if not rules.pressure_passages and not recheck:
                    return args
                checked = None

                def prove(origin, proposal):
                    nonlocal checked
                    if validate is not None:
                        validate(origin, proposal)
                    if rules.pressure_passages:
                        check_pressure_step(origin, proposal, acquire=False, retention=retention)
                    checked = origin, proposal

                def submit(tick):
                    origin, proposal = checked
                    if self._input_position is not origin or not dimension_is_current():
                        raise _StraightWalkUnsafe
                    if recheck:
                        validate(origin, proposal)
                    if rules.pressure_passages:
                        check_pressure_step(origin, proposal, acquire=False, proposal_tick=tick, retention=retention)

                return {**args, "validate_step": prove, "on_transport_send": submit}

            async def release_without_prediction():
                # A neutral packet releases input, but unverified terrain can still carry momentum.
                if self._unconfirmed_ground_release_tick is None:
                    self._unconfirmed_ground_release_tick = self._tick
                    self._unpredicted_release_tick = self._tick
                await self._send_input(False, hold_position=True)

            neutral = ((0.0, 0.0) if (use_ground_velocity and not passage_hold
                                    and self._unconfirmed_ground_release_tick is None) else None)
            if (planning and follow_wake is not None and ordinary_land and neutral is not None
                    and checked_strip is None and release_ground_step is None and release_walk_height is None
                    and not parkour_ground_cells and ladder_deck is None and water_footing is None
                    and self._observed_ground is True):
                # A server sprint report can arrive after the first neutral frame of a replan.
                # Prove that frame's dry coast so its paired walking-speed receipt remains usable.
                release_ground_step = check_dry_planning_coast
            release_tick, generation = self._tick, self._pose_generation
            correction = self._server_grounding
            observation = self.position_observation
            corrected_pose = None
            # A correction to an earlier input can leave unacknowledged movement after it.
            if (planning and neutral is not None and ordinary_land
                    and release_walk_height is None and not parkour_ground_cells
                    and isinstance(release_ground_step, partial)
                    and release_ground_step.func in (check_cruise_coast, check_contact_cruise)
                    and correction is not None and observation is not None
                    and observation.source == "CorrectPlayerMovePrediction"
                    and correction[0] == self._last_correction_tick == self._ground_correction_tick == release_tick - 1
                    and correction[1] and correction[2] is self._input_position is observation.position
                    and correction[3] == self._velocity == (0.0, 0.0, 0.0)
                    and observation.sequence != self._external_motion_position_sequence):
                corrected_pose = self._ordinary_prediction_pose()

            def check_corrected_coast(origin, proposal):
                # A new stationary ground report supersedes the old walking corridor.
                if (self._pose_generation != generation or self.position_observation is not observation
                        or self._server_grounding is not correction
                        or self._ordinary_prediction_pose() != corrected_pose
                        or self._observed_ground is not True or self._velocity != (0.0, 0.0, 0.0)
                        or origin != correction[2] or proposal != origin):
                    raise _StraightWalkUnsafe
                check_direct_step(origin, proposal, self._foot_cell(origin)[1])

            checked_ground = not sneak_changed and (passage_hold or neutral is not None and (
                checked_strip is not None or release_walk_height is not None
                or release_ground_step is not None or parkour_ground_cells
            ))

            def coasting():
                return (release_direct_coast and not sneak_changed and neutral is not None
                        and self._unconfirmed_ground_release_tick is None
                        and horizontal_speed() >= (_ICE_REST_SPEED if release_ice_cruise else _REST_SPEED))

            finished = False
            try:
                frame = 0
                while frame < 2 or (remaining > 0 and coasting()):
                    if not can_release_input():
                        break
                    if expired() and not sneak_changed:
                        if planning and frame == 0:
                            # A search can expire before its first checkpoint. Bound the neutral write separately.
                            async with asyncio.timeout(TICK_PERIOD_NS / 1e9):
                                if horizontal_speed() >= _REST_SPEED:
                                    await release_without_prediction()
                                else:
                                    await self._send_input(False, hold_position=(
                                        contact_cruise is not None or self._unconfirmed_ground_release_tick is not None
                                    ))
                            release_input = False
                            return True
                        return planning
                    if budgeted and remaining <= 0:
                        return False
                    if guard is not None and not guard():
                        return False
                    if self._unconfirmed_ground_release_tick is not None:
                        await self._send_input(False, hold_position=True, sneak_changed=sneak_changed and frame == 0)
                    elif active_sprint is not None and neutral is not None:
                        checked_follow_stop = (follow_budget_exit and ordinary_land and frame == 0
                                               and self._observed_sprint_speed_at is not None)
                        try:
                            checks = release_checks(check_sprint_coast, recheck=checked_follow_stop)
                            if checked_follow_stop:
                                checks["follow_stop_blocks"] = blocks
                            await send_contact_input(self._send_input, neutral, **checks)
                        except _StraightWalkUnsafe:
                            neutral = None
                            await release_without_prediction()
                    elif ladder_deck is not None and self._observed_ground is not True:
                        if neutral is not None and not sneak_changed and ladder_has_footing(self._input_position):
                            try:
                                await self._send_input(False, move_vector=neutral, predict_grounded=True,
                                                       **release_checks(partial(check_cruise_step, corridor=ladder_deck[1])))
                            except _StraightWalkUnsafe:
                                neutral = None
                                await self._send_input(False)
                        else:
                            await self._send_input(False, sneak_changed=sneak_changed and frame == 0)
                    elif neutral is not None and not sneak_changed:
                        origin = self._input_position
                        validate = release_ground_step
                        if corrected_pose is not None:
                            validate = check_corrected_coast
                        if validate is None and release_walk_height is not None:
                            validate = partial(check_surface_coast, release_walk_height)
                        if parkour_ground_cells:
                            validate = check_parkour_ground_step
                        contact_check = (contact_cruise if validate is contact_cruise
                                         and self._observed_ground is not True else None)
                        if contact_check is not None:
                            validate = None
                        try:
                            coast_check = validate
                            if has_passage_permissions:
                                def check_pressure_release(origin, proposal):
                                    if validate is not None:
                                        validate(origin, proposal)
                                    check_passage_runout(origin, proposal)

                                coast_check = check_pressure_release
                            recheck_cruise = (planning and follow_wake is not None and ordinary_land
                                              and isinstance(validate, partial) and validate.func is check_cruise_coast)
                            checks = release_checks(coast_check,
                                                    recheck=validate is check_dry_planning_coast or recheck_cruise,
                                                    retention=_ICE_RETENTION if release_ice_cruise else _GROUND_FRICTION)
                            if release_ice_cruise:
                                await self._send_input(False, move_vector=neutral, ice_cruise=True, **checks)
                            elif parkour_ground_cells or (validate is not None
                                    and water_has_footing(self._foot_cell(self._input_position)[1])):
                                await self._send_input(False, move_vector=neutral, walk_height=release_walk_height,
                                                       predict_grounded=True, **checks)
                            elif release_walk_height is tread_walk_height and tread_uses_traversal:
                                await send_traversal_input(self._send_input, neutral, walk_height=release_walk_height,
                                                           contact_sweep=tread_contact_sweep, **checks)
                            else:
                                await send_contact_input(self._send_input, neutral, walk_height=release_walk_height,
                                                         contact_sweep=tread_contact_sweep
                                                         if release_walk_height is tread_walk_height else None,
                                                          contact_cruise=contact_check,
                                                         supported_height=release_walk_height
                                                         is not None and release_walk_height in
                                                         (tread_walk_height, path_walk_height, carpet_walk_height),
                                                         **checks)
                            if self._input_position is ground_contact_position and self._input_position == origin:
                                # A block update during a stationary send can revoke the transferred contact.
                                feet = origin[0], origin[1] - 1.62, origin[2]
                                if release_walk_height is tread_walk_height and tread_uses_traversal:
                                    footing = traversal_footing(blocks, feet)
                                    supported = footing is not None and footing is not False
                                else:
                                    supported = blocks._level_walk_clearance(feet, feet) is True
                                if not supported:
                                    ground_contact_pose = ground_contact_position = None
                        except _StraightWalkUnsafe:
                            neutral = None
                            release_walk_height = None
                            if release_ground_step is not check_entry_coast:
                                release_ground_step = None
                            await release_without_prediction()
                    elif passage_hold and not sneak_changed and horizontal_speed() >= _REST_SPEED:
                        await release_without_prediction()
                    elif contact_cruise is not None and not sneak_changed:
                        await self._send_input(False, hold_position=True)
                    else:
                        await self._send_input(False, move_vector=neutral, sneak_changed=sneak_changed and frame == 0)
                    # A release counts against ticks if navigation subsequently continues.
                    if not legacy:
                        remaining -= 1
                    if planning:
                        release_input = False
                    frame += 1
                    if frame == 1 or active_sprint is not None or passage_hold or (remaining > 0 and coasting()):
                        await asyncio.sleep(0.05)
                if (active_sprint is not None and self._observed_sprint_speed_at is not None
                        and can_release_input() and not expired()):
                    # The verified sprint modifier can arrive after the forward release.
                    await asyncio.sleep(.05)
                while (passage_hold and not sneak_changed and remaining > 0 and can_release_input()
                       and not expired() and self._unconfirmed_ground_release_tick is None
                       and horizontal_speed() >= _REST_SPEED):
                    await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                    if can_release_input() and not expired() and horizontal_speed() >= _REST_SPEED:
                        await release_without_prediction()
                        remaining -= 1
                finished = not coasting()
                release_direct_coast = False
                return True
            finally:
                if (not finished and not sneak_changed and self._unconfirmed_ground_release_tick is None
                        and self._pose_generation == generation and can_release_input()):
                    if unsettled_walkoff is not None and unsettled_walkoff[1:] == (generation, self._teleport_pending):
                        # The transport could have accepted the direction before local velocity was committed.
                        require_ground_release_since(unsettled_walkoff[0])
                    elif checked_ground and horizontal_speed() >= (_ICE_REST_SPEED if release_ice_cruise else _REST_SPEED):
                        # An interrupted release leaves idle input in charge before coasting was settled.
                        self._unconfirmed_ground_release_tick = release_tick
                        self._unpredicted_release_tick = release_tick
                release_ice_cruise = False

        async def brake_sprint():
            if remaining <= 0 or not await release(budgeted=True):
                return outcome("budget")
            if not self._standard_ground_motion(blocks):
                return abandon("unknown", "edge_unavailable")
            return None

        async def release_at_arrival(cell):
            nonlocal release_input, aimed_cell, route
            moving = horizontal_speed() >= _REST_SPEED
            if release_input or moving or self._teleport_pending is not None or legacy:
                release_input |= moving or legacy
                await release()
                release_input = False
            aimed_cell = cell
            route = None

        def ordinary_transition_arrival_proven(landing, *, settling=False):
            """Use the same settled dry contact for suffix and window arrivals."""
            if (self._stop_requested or expired() or self._input_position is None
                    or self._foot_cell(self._input_position) != landing
                    or not (at_center if settling else reached_cell)(
                        landing, self._input_position[0], self._input_position[2])
                    or self._teleport_pending is not None or self._pending_landing is not None
                    or self._unconfirmed_ground_release_tick is not None or self._jump_floor_y is not None
                    or self._jump_was_pressed
                    or self._position_sequence == self._external_motion_position_sequence
                    or not self._standard_ground_motion(blocks) or not self._ray_pose_current
                    or (not settling and (horizontal_speed() >= _REST_SPEED or release_input))
                    or abs(self._velocity[1]) >= _REST_SPEED
                    or abs(self._input_position[1] - landing[1] - 1.62) > .001
                    # An idle-fall witness may retain the last airborne correction's
                    # velocity despite a committed dry contact. Require the same current
                    # contact proof whenever that velocity is still present.
                    or ((self._fall_velocity is not None or self._observed_ground is not True)
                        and self._idle_contact_at(blocks, landing[1]) is None)):
                return False
            x, eye_y, z = self._input_position
            feet = x, eye_y - 1.62, z
            return blocks._level_walk_clearance(feet, feet) is True

        async def retain_transition_window_arrival(landing):
            """Let the ordinary partial-endpoint arrival own a proved window handoff."""
            if (window_origins is None or active_plan is None or active_plan.status != "partial"
                    or active_plan.endpoint != landing or landing in window_origins
                    or not partial_advances(current_goal, landing)
                    or not ordinary_transition_arrival_proven(landing)):
                return False
            # Preserve active_plan, including any proof handoffs; the usual
            # arrival continuation rechecks the stance, advances the window
            # only under its existing metric, and retains the original bounds.
            await release_at_arrival(landing)
            return True

        def transition_completion_stamp():
            return (self._input_position, self._position_sequence, self._pose_generation,
                    self._prediction_pose_revision, self._input_origin_revision, blocks._navigation_revision)

        def anchor_transition_suffix(landing):
            nonlocal anchor, aimed_cell, corner_corridor, last_cruise_corridor, recenter_corridor, skipped_corner
            nonlocal gap_walk_origin, flat_walk_origin, walk_origin, last_ground_release
            nonlocal ground_contact_pose, ground_contact_position, path_frames, rolling
            # Keep the landing at the head for the normal arrival and next-edge checks.
            anchor = landing
            aimed_cell = corner_corridor = last_cruise_corridor = recenter_corridor = skipped_corner = None
            gap_walk_origin = flat_walk_origin = walk_origin = last_ground_release = None
            ground_contact_pose = ground_contact_position = None
            path_frames = ()
            rolling = False

        async def retain_ordinary_transition_arrival(source, landing, *, completion_stamp=None):
            nonlocal release_input
            if completion_stamp is None:
                completion_stamp = transition_completion_stamp()
                if emit_event is not None:
                    emit_event(NavigationEvent("transition_completed", original_goal, plan=active_plan))
            if await retain_transition_window_arrival(landing):
                return True
            block_face = isinstance(goal, BlockFaceGoal)
            if (abs(source[1] - landing[1]) != 1
                    or not isinstance(goal, (FootGoal, NearXZGoal, BlockFaceGoal)) or preferred_goal is not None
                    or active_plan is None or active_plan.status not in ("partial", "found")
                    or route is None or len(route) < 2 or route[0] != landing
                    or active_plan.nodes[-len(route):] != tuple(route)
                    or (not block_face and (rules.max_digs != 0 or rules.max_placements != 0))
                    or active_plan.edits or active_plan.passages or terrain_prefix
                    or planned_edit or planned_passage or edit_submitted or proof_handoffs
                    or passage_pause or passage_hold or opened_passages or pressure_passages or unrestored_passage
                    or near_anchor is not None or follow_wake is not None
                    or parkour_ground_cells or ladder_deck is not None or water_footing is not None
                    or completion_stamp != transition_completion_stamp()):
                return False
            if block_face:
                # Permission to edit does not make this observed route an
                # edit proof. Only retain a wholly ordinary, still-matching
                # suffix, and preserve the existing settled arrival contract.
                plan, suffix = active_plan, tuple(route)
                target = blocks.observed_block(goal.position)
                if target is None or target.is_air is not False or plan.goal != goal:
                    return False
                def resource_stamp():
                    if not edits_enabled:
                        return None
                    value = edit_resources(search_rules(), None)
                    dig, count, materials = value.plan_inputs()
                    return value.snapshot, dig is not None, count, materials, value.mine_denied, value.build_denied

                resources = resource_stamp()

                def unchanged():
                    # Neutral coasting may legitimately move the input origin.
                    # A new correction, incompatible pose or terrain revision
                    # invalidates this particular transition witness.
                    stamp = transition_completion_stamp()
                    return (not self._stop_requested and not expired() and can_release_input()
                            and self._unconfirmed_ground_release_tick is None
                            and stamp[1:4] == completion_stamp[1:4] and stamp[5] == completion_stamp[5]
                            and active_plan is plan and route is not None and tuple(route) == suffix
                            and blocks.observed_block(goal.position) == target
                            and resource_stamp() == resources)

                def goal_still_matches():
                    latest = resolve_search_goal(goal)
                    if latest.block_exists is not True:
                        return False
                    if plan.status == "partial":
                        return partial_advances(latest, plan.endpoint)
                    return graph.check_goal(latest, plan.endpoint)[0] is True

                if not unchanged() or not goal_still_matches():
                    return False
                if not ordinary_transition_arrival_proven(landing):
                    # Do only the same neutral release an ordinary arrival
                    # would already need before a replan. Never force a pose.
                    if (remaining <= 0 or not (release_input or horizontal_speed() >= _REST_SPEED)
                            or not ordinary_transition_arrival_proven(landing, settling=True)
                            or not await release(budgeted=True, guard=unchanged)):
                        return False
                    release_input = False
                if not unchanged() or not goal_still_matches():
                    return False
            if not ordinary_transition_arrival_proven(landing):
                return False
            # An idle contact can enter an axial descent through the existing
            # fresh-plan entry-motion proof. Do not exchange that for the
            # ordinary in-route descent executor, which needs other footing.
            if route[1][1] < landing[1] and self._idle_contact_at(blocks, landing[1]) is not None:
                return False
            # A committed transition proves only the landing. The remaining
            # route owns no old movement lease; recheck its next live edge,
            # and let the normal route loop validate each subsequent edge.
            if walk_leg(landing, route[1], live_departure=True) is not True:
                return False
            flat_watch.update(route)
            anchor_transition_suffix(landing)
            return True

        def direct_grounded(level, *, ice=False):
            if ice and (blocks._protocol != 2225 or self._observed_ground is not True
                        or self._position_sequence == self._external_motion_position_sequence
                        or self._unconfirmed_ground_release_tick is not None
                        or self._predicted_descent is not None
                        or not all(map(math.isfinite, self._velocity))):
                return False
            return (self._teleport_pending is None and self._pending_landing is None
                    and self._jump_floor_y is None and self._fall_velocity is None
                    and self._observed_ground is not False
                    and self._at_standing_height(level, tolerance=.001) and cruise_has_footing(level)
                    and self._standard_ground_motion(blocks))

        def direct_clear(level, x, z, dx, dz, checked, *, in_bounds=None, ice=False):
            in_bounds = graph.in_bounds if in_bounds is None else in_bounds
            stance = partial(_dry_ice_stance, blocks) if ice else dry_cruise_stance
            for cell in _walking_segment_cells(level, x, z, dx, dz):
                if not in_bounds(cell):
                    return False
                if cell not in checked:
                    if not stance(cell):
                        return False
                    checked.add(cell)
            return True

        def check_direct_step(origin, proposal, level, checked=None, *, in_bounds=None, ice=False):
            if proposal[1] != origin[1] or not direct_grounded(level, ice=ice):
                raise _StraightWalkUnsafe
            checked = set() if checked is None else checked
            x, _, z = origin
            dx, dz = proposal[0] - x, proposal[2] - z
            retention = _ICE_RETENTION if ice else _GROUND_FRICTION
            drag_loss = 1 - retention
            clear = partial(direct_clear, level, checked=checked, in_bounds=in_bounds, ice=ice)
            if not clear(x, z, dx / drag_loss, dz / drag_loss):
                raise _StraightWalkUnsafe
            # Bedrock can resolve either horizontal axis first, including while coasting.
            while dx or dz:
                tail = max(abs(dx), abs(dz)) < _REST_SPEED
                if tail:
                    dx, dz = dx / drag_loss, dz / drag_loss
                if not (clear(x, z, dx, 0) and clear(x + dx, z, 0, dz)
                        and clear(x, z, 0, dz) and clear(x, z + dz, dx, 0)):
                    raise _StraightWalkUnsafe
                if tail:
                    break
                x, z = x + dx, z + dz
                dx, dz = dx * retention, dz * retention

        def ice_straight_leg(anchor, cells):
            nodes = iter(cells)
            first = next(nodes, None)
            if first == anchor:
                first = next(nodes, None)
            if first is None:
                return None
            dx, dy, dz = (b - a for a, b in zip(anchor, first, strict=True))
            if dy or abs(dx) + abs(dz) != 1 or not _dry_ice_stance(blocks, first):
                return None
            last = first
            for cell in nodes:
                if cell != (last[0] + dx, last[1], last[2] + dz) or not _dry_ice_stance(blocks, cell):
                    break
                last = cell
            return last if last != first else None

        def direct_route(nodes):
            return (not rules._ordinary_steps_only and len(nodes) > 1 and all(a[1] == b[1] and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1
                                           for a, b in pairwise(nodes)) and all(map(dry_cruise_stance, nodes)))

        def direct_exit_open(window, next_window, stance, exit_cell):
            dx, dz = exit_cell[0] - stance[0], exit_cell[2] - stance[2]
            return (dry_cruise_stance(stance) and dry_cruise_stance(exit_cell)
                    and window._window_handoff_open(stance, exit_cell, dx, dz, next_window=next_window))

        def direct_window_clear(level, start, end, next_window):
            if not next_window.in_bounds((math.floor(end[0]), level, math.floor(end[1]))):
                following = _direct_window_exit(next_window, level, start, end)
                if following is None:
                    return False
                stance, exit_cell, boundary = following
                axis = 0 if stance[0] != exit_cell[0] else 1
                dx, dz = boundary[0] - start[0], boundary[1] - start[1]
                distance = abs((dx, dz)[axis])
                # Leave the following window's boundary footprint to its own proof.
                scale = max(0., 1. - .5 / distance) if distance else 0.
                end = start[0] + dx * scale, start[1] + dz * scale
            return direct_clear(level, *start, end[0] - start[0], end[1] - start[1], set(),
                                in_bounds=lambda cell: graph.in_bounds(cell) or next_window.in_bounds(cell))

        async def direct_window_handoff(current, current_goal, destination, *, approach=None):
            nonlocal staging_window
            x, _, z = self._input_position
            start, end = (x, z), (destination[0] + .5, destination[2] + .5)
            level = current[1]
            crossing = _direct_window_exit(graph, level, start, end)
            if crossing is None or (approach is not None and crossing[:2] != approach):
                return None
            stance, exit_cell, _ = crossing
            metric = graph._window_metric(current_goal, start=current)
            if (stance in window_origins or metric is None
                    or metric(stance) >= min(metric(graph.origin), metric(current))):
                return None
            next_window = graph._with_origin(stance)
            if (not direct_exit_open(graph, next_window, stance, exit_cell)
                    or not direct_window_clear(level, start, end, next_window)):
                return None
            if expired() or expanded >= rules.max_expansions:
                return outcome("budget")
            staging_window = True
            searched = await search_live(stance, current_goal, None, next_window.rules, _NO_EDIT_RESOURCES,
                                         staged_window=next_window)
            staging_window = False
            if searched is None:
                return None
            plan, _, _, _ = searched
            if plan.status == "budget" or expired():
                return outcome("budget")
            if (plan.status not in ("found", "partial") or plan.edits or plan.passages
                    or not direct_route(plan.nodes) or plan.nodes[0][1] != level
                    or (approach is not None and plan.nodes[1] != exit_cell)):
                return None
            return _DirectWindowHandoff(stance, exit_cell, plan), next_window

        def direct_handoff_clear(level, start, end, handoff, next_window):
            crossing = _direct_window_exit(graph, level, start, end)
            if (crossing is None or crossing[:2] != (handoff.stance, handoff.next_cell)
                    or not direct_exit_open(graph, next_window, handoff.stance, handoff.next_cell)
                    or not direct_route(handoff.plan.nodes)
                    or any(next_window.edge(a, b) is not True for a, b in pairwise(handoff.plan.nodes))):
                return False
            return direct_window_clear(level, start, end, next_window)

        def outside_direct_line(line, x, z):
            ox, oz, dx, dz = line
            sx, sz = x - ox, z - oz
            along = sx * dx + sz * dz
            # Ignore arithmetic noise at an unchanged heading. The proposed
            # frame still uses an exact sweep from the actual feet.
            return (not 0 <= along <= dx * dx + dz * dz
                    or abs(sx * dz - sz * dx) > 1e-6 * math.hypot(dx, dz))

        async def walk_direct(cell, *, across_windows=False, ascent_landing=None, local_crossing=None, ice=False, bypass=None):
            nonlocal remaining, submitted, release_input, release_ground_step, release_walk_height
            nonlocal walk_slot_ns, walk_completed_ns, direct_walk_failed
            nonlocal active_plan, release_ice_cruise, unsettled_walkoff
            nonlocal anchor, route, rolling, corner_corridor, last_cruise_corridor, recenter_corridor
            level = cell[1]
            target = (cell[0] + .5, cell[2] + .5) if bypass is None else bypass[1]
            local_edge = ((bypass[0], cell) if bypass is not None else
                          None if ascent_landing is None else (ascent_landing, cell))

            handoff, next_window = local_crossing or (None, None)

            def within_verified_windows(cell):
                return graph.in_bounds(cell) or (next_window is not None and next_window.in_bounds(cell))

            bounds = within_verified_windows if across_windows or local_crossing is not None else None
            def coast_guard(origin, proposal):
                check_direct_step(origin, proposal, level, in_bounds=bounds, ice=ice)
                if bypass is not None:
                    check_passage_runout(origin, proposal, bypass=True)

            inputs = dict(ice_cruise=True, on_transport_send=mark_walkoff_submission) if ice else {}
            sent = False
            reason = "edge_unavailable"
            verified_line = verified_revision = verified_pose = None
            while True:
                if (result := interrupted()) is not None:
                    return result
                if bypass is not None and not passage_motion_released():
                    if not await wait_passage_frame():
                        return outcome("budget")
                    continue
                position = self._input_position
                if position is None:
                    return abandon("unknown", "position_changed")
                if not direct_grounded(level, ice=ice):
                    break
                x, _, z = position
                if (not ice and not sent and local_edge is None and not across_windows and local_crossing is None
                        and min(abs(target[0] - x), abs(target[1] - z)) <= 1e-8):
                    return False
                if local_edge is not None and self._foot_cell(position) not in local_edge:
                    reason = "position_changed"
                    break
                revision = blocks._navigation_revision
                if revision != verified_revision:
                    if local_edge is not None:
                        if graph.edge(*local_edge) is not True:
                            break
                    elif local_crossing is None and not ice:
                        current_goal = self._navigation_goal(blocks, goal, instances, visibility_budget=visibility_budget)
                        if graph.check_goal(current_goal, cell)[0] is not True:
                            reason = "goal_unmatched"
                            break
                close_to_target = (math.hypot(target[0] - x, target[1] - z) <= .08
                                   if ice or bypass is not None else at_center(cell, x, z))
                if ice:
                    arrived = close_to_target and horizontal_speed() == 0.0
                elif bypass is None:
                    arrived = reached_cell(cell, x, z)
                else:
                    arrived = (self._foot_cell(position) == cell and close_to_target
                               and horizontal_speed() < _REST_SPEED)
                if arrived:
                    if local_edge is not None:
                        return True
                    if await finish_walk_segment():
                        continue
                    if ice:
                        if remaining < 2 or not await release(budgeted=True):
                            return outcome("budget")
                        release_input = False
                        release_ground_step = None
                    else:
                        await release_at_arrival(cell)
                    return True
                if remaining <= 0:
                    return outcome("budget")
                dx, dz = target[0] - x, target[1] - z
                checked = set()
                pose = self._pose_generation, self._last_correction_tick
                if across_windows and handoff is None and not graph.in_bounds(cell):
                    staged = await direct_window_handoff(self._foot_cell(position), current_goal, cell)
                    if isinstance(staged, NavigationResult):
                        return staged
                    if staged is None:
                        break
                    handoff, next_window = staged
                if (revision != verified_revision or pose != verified_pose
                        or outside_direct_line(verified_line, x, z)):
                    if not (direct_handoff_clear(level, (x, z), target, handoff, next_window) if handoff
                            else direct_clear(level, x, z, dx, dz, checked, ice=ice)):
                        break
                    verified_revision, verified_pose = revision, pose
                    verified_line = x, z, dx, dz
                previous_rotation = self._rotation
                if ((ice or isinstance(goal, FootGoal) and cell == goal.position and local_crossing is None
                     and local_edge is None and handoff is None and self._observed_ground is True)
                        and self._foot_cell(self._input_position) == cell and close_to_target):
                    # Keep the packet's facing fixed while countering the remaining motion.
                    self._set_facing(*previous_rotation)
                    yaw = math.radians(previous_rotation[1])
                    if ice:
                        directions = self._ground_target_directions(0., 0., yaw, ice_cruise=True)
                    else:
                        directions = self._ground_target_directions(0., 0., yaw)
                else:
                    directions = ground_directions(dx, dz, ice=ice)
                if directions is None:
                    self._rotation = previous_rotation
                    break
                def validate(origin, proposal):
                    nonlocal release_input, release_ground_step, release_walk_height, release_direct_coast, release_ice_cruise
                    if local_edge is not None and self._foot_cell(proposal) not in local_edge:
                        raise _StraightWalkUnsafe
                    if handoff and not graph.in_bounds(self._foot_cell(proposal)):
                        crossing = _direct_window_exit(graph, level, origin[::2], proposal[::2])
                        if crossing is None or crossing[:2] != (handoff.stance, handoff.next_cell):
                            raise _StraightWalkUnsafe
                    check_direct_step(origin, proposal, level, checked, in_bounds=bounds, ice=ice)
                    # A cancellation can interrupt transport after the frame has been sent.
                    release_input = True
                    release_walk_height = None
                    release_ground_step = coast_guard
                    release_direct_coast = local_edge is None
                    release_ice_cruise = ice

                slot = perf_counter_ns() if walk_slot_ns is None else walk_slot_ns
                try:
                    slot = await send_ground_frame(directions, inputs, validate, slot, bypass=bypass is not None,
                                                   track_walk=True)
                    if ice:
                        unsettled_walkoff = None
                except _PassageRunoutBlocked:
                    self._rotation = previous_rotation
                    if bypass is None:
                        break
                    if not await wait_passage_frame(brake=coast_guard):
                        return outcome("budget")
                    walk_slot_ns = None
                    continue
                except _StraightWalkUnsafe:
                    self._rotation = previous_rotation
                    break
                sent = True
                submitted += int(max(map(abs, directions)) > .01)
                remaining -= 1
                walk_completed_ns = perf_counter_ns()
                walk_slot_ns = await wait_walk_slot(_next_input_slot(slot, walk_completed_ns))
                if handoff is not None and (result := interrupted()) is not None:
                    return result
                position = self._input_position
                if handoff is not None and position is None:
                    reason = "position_changed"
                    break
                if handoff is not None and not graph.in_bounds(self._foot_cell(position)):
                    crossing = _direct_window_exit(graph, level, (x, z), position[::2])
                    if (crossing is None or crossing[:2] != (handoff.stance, handoff.next_cell)
                            or (local_crossing is not None and self._foot_cell(position) != handoff.next_cell)
                            or (self._pose_generation, self._last_correction_tick) != pose
                            or not direct_grounded(level)
                            or (blocks._navigation_revision != revision
                                and not direct_handoff_clear(level, (x, z), target, handoff, next_window))):
                        reason = "position_changed"
                        break
                    graph.origin = handoff.stance
                    window_origins.add(handoff.stance)
                    active_plan = handoff.plan
                    if local_crossing is not None:
                        anchor = handoff.stance
                        route = deque(active_plan.nodes[1:])
                        rolling = True
                        last_cruise_corridor = (anchor, route[0])
                        corner_corridor = recenter_corridor = None
                        flat_watch.update(active_plan.nodes)
                    handoff = next_window = None
                    verified_revision = None
                    if emit_event is not None:
                        emit_event(NavigationEvent("plan", original_goal, plan=active_plan, adopted=True))
                    if on_plan is not None:
                        report_adopted_plan(active_plan)
                    if local_crossing is not None:
                        return True
            if not sent and reason != "goal_unmatched":
                return False
            invalidate(reason)
            if sent:
                await finish_walk_segment()
                if remaining < 2 or not await release(budgeted=True):
                    return outcome("budget")
                release_input = False
                release_ground_step = None
                if remaining <= 0 and horizontal_speed() >= _REST_SPEED:
                    return outcome("budget")
                # Replan orthogonally if the shortcut or its braking path became unsafe.
                if local_edge is None and local_crossing is None:
                    direct_walk_failed = reason == "edge_unavailable"
                if bounds is not None and (self._input_position is None
                                           or not graph.in_bounds(self._foot_cell(self._input_position))):
                    return outcome("unknown")
            return True
        def passage_event(action, phase):
            if emit_event is not None:
                emit_event(NavigationEvent("passage", original_goal, plan=active_plan,
                                           passage=action, passage_phase=phase))

        def passage_unchanged(lease):
            return (lease.observation.revision == lease.revision
                    and lease.observation.current() == lease.opened)

        def passage_target_points():
            return resolve_search_goal(goal).moving_points()

        def passage_timeout_outcome():
            if passage_arrival is not None and dimension_is_current():
                cell, matches, eye, revision, targets = passage_arrival
                if (eye == self._input_position and revision == blocks._navigation_revision
                        and targets == passage_target_points()):
                    return outcome("budget", cell, matches)
            return outcome("budget")

        def finish_passage_restorations():
            nonlocal unrestored_passage
            for lease in tuple(opened_passages.values()):
                watch = lease.observation
                if not lease.restoring or not watch.receipt.done():
                    continue
                receipt = watch.receipt.result()
                changed = not passage_unchanged(lease)
                watch.disarm()
                watch.release()
                opened_passages.pop(lease.action.position)
                if receipt is not None and lease.opened.matches_toggle(receipt[0]):
                    after, revision = receipt
                    if watch.revision == revision and after == lease.original:
                        passage_event(lease.action, "restored")
                        continue
                    if watch.revision == revision:
                        unrestored_passage = "passage_closed_orientation_changed"
                        passage_event(lease.action, "restore_unknown")
                        continue
                if changed and watch.opening_still_known():
                    passage_event(lease.action, "external_change")
                    continue
                unrestored_passage = "passage_external_change" if changed else "passage_restore_unconfirmed"
                passage_event(lease.action, "external_change" if changed else "restore_unknown")

        async def wait_passages(leases):
            previous = self._navigation_wake
            wake = previous or asyncio.Event()
            self._navigation_wake = wake
            with ExitStack() as cleanup:
                cleanup.callback(setattr, self, "_navigation_wake", previous)
                if previous is None:
                    cleanup.callback(self.packets.subscribe_raw(lambda _: wake.set()))
                    cleanup.callback(self.packets.subscribe_reader_end(lambda _: wake.set()))
                wake.clear()
                if interrupted() is None and not any(lease.observation.receipt.done() for lease in leases):
                    await wake.wait()

        @asynccontextmanager
        async def watch_passages():
            try:
                yield
            except asyncio.CancelledError:
                if not timeout.expired() and opened_passages and rules.pressure_passages:
                    try:
                        async with asyncio.timeout(.6):
                            for lease in tuple(opened_passages.values()):
                                if not any(door == lease.action.position for _, door in rules.pressure_passages):
                                    continue
                                if not lease.restoring and remaining >= 2:
                                    await execute_passage(lease.action, lease)
                                if lease.restoring and not lease.observation.receipt.done():
                                    await asyncio.wait((lease.observation.receipt,))
                    except (TimeoutError, OSError, asyncio.CancelledError):
                        pass
                raise
            finally:
                if blocked_passage_motion is not None and dimension_is_current():
                    require_ground_release_since(blocked_passage_motion)
                finish_passage_restorations()
                for lease in opened_passages.values():
                    phase = "restore_unknown" if passage_unchanged(lease) else "external_change"
                    passage_event(lease.action, phase)
                for watch in pressure_passages.values():
                    if watch.pending_click is None:
                        passage_event(watch.action, "external_change" if watch.external else "restore_unknown")
                passage_cleanup.close()

        def passage_stance(cell, eye):
            return (eye is not None and self._foot_cell(eye) == cell and reached_cell(cell, eye[0], eye[2])
                    and self._observed_ground is not False and self._teleport_pending is None
                    and self._fall_velocity is None and horizontal_speed() < _REST_SPEED
                    and self._stationary_mining_pose() is not None and graph.walk_stance(cell) is True
                    and self._navigation_start_status(graph, cell) is None)

        def passage_clear(position, eye):
            own_box = _upright_box((eye[0], eye[1] - 1.62, eye[2]), 2 * _PLAYER_HALF_WIDTH, 1.8)
            x, y, z = position
            return not any(_placement_blocked((x, level, z), (own_box,)) for level in (y, y + 1))

        def passage_actor(cells, sweep=None):
            for players in (False, True):
                for cell in cells:
                    boxes = tuple(self._navigation_placement_boxes(
                        blocks, unresolved_near=cell, players=players, passage_sweep=sweep))
                    if sweep is None:
                        x, y, z = cell
                        occupied = any(_placement_blocked((x, level, z), boxes) for level in (y, y + 1))
                    else:
                        lo, hi = sweep
                        occupied = any(all(a < d and c < b for a, b, c, d in zip(lo, hi, low, high, strict=True))
                                       for low, high in boxes)
                    if occupied:
                        return "player" if players else "actor"
            return None

        def passage_competitor(position):
            if self._entities is None:
                return False
            spectator = self.packets.protocol.binding.GameType.SPECTATOR
            x, y, z = position
            for entity in self._entities.snapshot():
                if entity.runtime_id == self.player_id or entity.actor_type != _PLAYER or entity.position is None:
                    continue
                view = self._entities._player_views.get(entity.runtime_id)
                if view is not None and view.game_mode == spectator:
                    continue
                px, py, pz = entity.position
                if (abs(py - y) <= _ORDINARY_MINING_REACH + 2
                        and math.hypot(px - (x + .5), pz - (z + .5)) <= _ORDINARY_MINING_REACH + 1):
                    return True
            return False

        def passage_sweep(origin, end):
            a, b = (_upright_box((x, y - 1.62, z), 2 * _PLAYER_HALF_WIDTH, 1.8) for x, y, z in (origin, end))
            return tuple(map(min, zip(a[0], b[0], strict=True))), tuple(map(max, zip(a[1], b[1], strict=True)))

        def check_passage_actors(cells, origin, end):
            obstruction = passage_actor(cells, passage_sweep(origin, end))
            if obstruction == "player":
                raise _PassagePlayerBlocked
            if obstruction is not None:
                raise _StraightWalkUnsafe

        def entity_in_passage_sweep(origin, end, *, include_nonplayers=False):
            lo, hi = passage_sweep(origin, end)
            categories = (True, False) if include_nonplayers else (True,)
            return any(all(a < d and c < b for a, b, c, d in zip(lo, hi, low, high, strict=True))
                       for players in categories
                       for low, high in self._navigation_placement_boxes(blocks, players=players))

        def is_passage_runout(footprint):
            for plate, door in rules.pressure_passages:
                sides = tuple(2 * a - b for a, b in zip(plate, door, strict=True)), tuple(
                    2 * b - a for a, b in zip(plate, door, strict=True))
                if footprint.intersection(sides) and graph.pressure_passage(plate, door) is not None:
                    return True
            doors = rules.open_passages
            if rules.allow_open_doors:
                doors = {door for x, y, z in footprint for door in (
                    (x - 1, y, z), (x + 1, y, z), (x, y, z - 1), (x, y, z + 1),
                ) if graph.possible_passage_click(door)}
            for door in doors:
                if door in rules.excluded_passages:
                    continue
                nearby = tuple(cell for cell in footprint if cell[1] == door[1]
                               and abs(cell[0] - door[0]) + abs(cell[2] - door[2]) == 1)
                if nearby and (state := _read_passage(blocks, door)) is not None:
                    if any(cell[state.travel_axis] != door[state.travel_axis] for cell in nearby):
                        return True
            return False

        def check_passage_runout(origin, proposal, *, bypass=False):
            if self._entities is None or not (bypass or has_passage_permissions):
                return False
            x, _, z = origin
            dx = (proposal[0] - x) / (1 - _GROUND_FRICTION)
            dz = (proposal[2] - z) / (1 - _GROUND_FRICTION)
            if not bypass and not is_passage_runout(set(_walking_sweep(self._foot_cell(origin)[1], x, z, dx, dz))):
                return False
            if entity_in_passage_sweep(origin, (x + dx, proposal[1], z + dz), include_nonplayers=bypass):
                raise _PassageRunoutBlocked((dx, dz))
            return True

        async def sidestep_passage(obstruction):
            origin = self._input_position
            current = self._foot_cell(origin)
            dx, dz = obstruction.delta
            if horizontal_speed() >= _REST_SPEED or not direct_grounded(current[1]) or not (dx or dz):
                return False
            if abs(dx) > abs(dz):
                forward = math.copysign(1, dx), 0
                sides = ((0, -1), (0, 1))
            else:
                forward = 0, math.copysign(1, dz)
                sides = ((-1, 0), (1, 0))
            fx, fz = map(int, forward)
            paths = []
            for ox, oz in sides:
                side = current[0] + ox, current[1], current[2] + oz
                beyond = side[0] + fx, side[1], side[2] + fz
                if (not all(map(dry_cruise_stance, (current, side, beyond)))
                        or graph.edge(current, side) is not True or graph.edge(side, beyond) is not True):
                    continue
                # Move sideways from the actual feet before converging on the next centre.
                target = (side[0] + .5 if ox else origin[0], origin[1], side[2] + .5 if oz else origin[2])
                farther = beyond[0] + .5, origin[1], beyond[2] + .5
                checked = set()
                if (not direct_clear(current[1], origin[0], origin[2], target[0] - origin[0], target[2] - origin[2], checked)
                        or not direct_clear(current[1], target[0], target[2], farther[0] - target[0], farther[2] - target[2], checked)
                        or entity_in_passage_sweep(origin, target, include_nonplayers=True)
                        or entity_in_passage_sweep(target, farther, include_nonplayers=True)):
                    continue
                paths.append((side, target[::2]))
            if not paths:
                return False
            metric = graph._window_metric(current_goal, start=current)
            side, target = min(paths, key=lambda option: metric(option[0])) if metric is not None else paths[0]
            result = await walk_direct(side, bypass=(current, target))
            if result is True:
                invalidate("position_changed")
            return result

        def check_passage_brake(origin, proposal, brake, *, proposal_tick=None):
            pressure = rules.pressure_passages and check_pressure_step(
                origin, proposal, acquire=False, proposal_tick=proposal_tick,
            )
            # A verified pressure plate has its own flat coast across both terrain layers.
            if (brake is not check_level_coast or not pressure or self._observed_ground is not True
                    or proposal[1] != origin[1] or not self._at_standing_height(self._foot_cell(origin)[1], tolerance=.001)
                    or all(origin[axis] != proposal[axis] for axis in (0, 2))):
                brake(origin, proposal)
            check_passage_runout(origin, proposal)

        async def wait_passage_frame(*, brake=None, walk_height=None):
            nonlocal remaining, blocked_passage_motion, release_input, release_ground_step, release_walk_height
            nonlocal blocked_passage_brake
            may_brake = blocked_passage_motion is None
            if not may_brake:
                grounding = self._server_grounding
                may_brake = (grounding is not None and grounding[0] >= blocked_passage_motion and grounding[1]
                             and grounding[2] is self.position is self._input_position and grounding[3] is self._velocity)
                if may_brake and blocked_passage_brake is not None:
                    brake, walk_height = blocked_passage_brake
            if remaining > 0 and may_brake and brake is not None and horizontal_speed() >= _REST_SPEED:
                tick = self._tick
                checked = submitted_tick = None

                def prove(origin, proposal):
                    nonlocal checked
                    if (self._input_position is not origin or not dimension_is_current()
                            or self._position_sequence == self._external_motion_position_sequence
                            or self._observed_ground is False or not self._standard_ground_motion(blocks)):
                        raise _StraightWalkUnsafe
                    check_passage_brake(origin, proposal, brake, proposal_tick=tick)
                    checked = origin, proposal

                def mark_submission(submitted):
                    nonlocal submitted_tick
                    prove(*checked)
                    submitted_tick = submitted

                try:
                    await send_contact_input(self._send_input, (0., 0.), validate_step=prove, walk_height=walk_height,
                                             contact_sweep=brake, on_transport_send=mark_submission)
                except (Exception, asyncio.CancelledError) as error:
                    if submitted_tick is not None:
                        blocked_passage_motion = submitted_tick
                        blocked_passage_brake = (brake, walk_height)
                        release_input = False
                        release_walk_height = release_ground_step = None
                    if not isinstance(error, _StraightWalkUnsafe):
                        raise
                    if submitted_tick is not None:
                        remaining -= 1
                        await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                        return True
                else:
                    remaining -= 1
                    blocked_passage_motion = blocked_passage_brake = None
                    release_input = horizontal_speed() >= _REST_SPEED
                    release_walk_height, release_ground_step = walk_height, brake
                    await asyncio.sleep(TICK_PERIOD_NS / 1e9)
                    return True
            if horizontal_speed() >= _REST_SPEED and blocked_passage_motion is None:
                blocked_passage_motion = self._tick
                blocked_passage_brake = (brake, walk_height) if brake is not None else None
            release_input = False
            release_walk_height = release_ground_step = None
            if remaining <= 0:
                return False
            await self._send_input(False, hold_position=True)
            remaining -= 1
            await asyncio.sleep(TICK_PERIOD_NS / 1e9)
            return True

        def passage_motion_released():
            nonlocal blocked_passage_motion, blocked_passage_brake
            if blocked_passage_motion is None:
                return True
            grounding = self._server_grounding
            if (grounding is None or grounding[2] is not self.position
                    or not _ground_release_confirmed(grounding, blocked_passage_motion)):
                return False
            blocked_passage_motion = blocked_passage_brake = None
            return True

        def relinquish_passage(lease):
            position = lease.action.position
            opened_passages.pop(position)
            lease.observation.release()
            shared_passages[position] = lease.original, lease.opened
            if not lease.passed:
                deferred_shared_passages.add(position)
            pending = pending_pressure_watch(lease)
            if pending is None:
                passage_event(lease.action, "external_change")
            else:
                pending.pending_click = None
                pending.external = True

        def shared_passage_closed(position):
            state = _read_passage(blocks, position)
            return (state is not None and not state.opened
                    and any(prior.same_passage(state) for prior in shared_passages[position]))

        async def wait_shared_passages():
            revision, sequence = blocks._navigation_revision, self._position_sequence
            while (blocks._navigation_revision == revision and self._position_sequence == sequence
                   and any(map(shared_passage_closed, deferred_shared_passages))):
                if (result := interrupted()) is not None:
                    return result
                if not await wait_passage_frame():
                    return outcome("budget")
            return None

        def passage_crossings():
            position = self._input_position
            for lease in opened_passages.values():
                lease.entered |= self._foot_cell(position) == lease.action.position
                axis = lease.opened.travel_axis
                lower = lease.action.position[axis]
                if lease.action.stance[axis] < lower:
                    passed = position[axis] - _PLAYER_HALF_WIDTH >= lower + 1
                else:
                    passed = position[axis] + _PLAYER_HALF_WIDTH <= lower
                if lease.entered and passed and not lease.passed:
                    lease.passed = True
                    passage_event(lease.action, "passed")

        def pressure_footprint(plate, eye):
            return (eye is not None and abs(eye[1] - (plate[1] + 1.62)) <= .063
                    and plate in _walking_footprint(plate[1], eye[0], eye[2]))

        def check_pressure_step(origin, proposal, *, acquire=True, proposal_tick=None,
                                retention=_GROUND_FRICTION, approaching=False):
            if origin is None or proposal is None:
                return
            level = self._foot_cell(origin)[1]
            end = tuple(a + (b - a) / (1 - retention) for a, b in zip(origin, proposal))
            touching = set(_walking_sweep(level, origin[0], origin[2], proposal[0] - origin[0], proposal[2] - origin[2]))
            coast = tuple(_walking_sweep(level, origin[0], origin[2], end[0] - origin[0], end[2] - origin[2]))
            checked_plate = False
            for plate in coast:
                block = blocks.observed_block_state(plate)
                if (plate in graph.excluded_pressure_plates
                        and (block is None or block.name.endswith("_pressure_plate"))):
                    raise _StraightWalkUnsafe
                if block is None or not block.name.endswith("_pressure_plate"):
                    continue
                pairs = tuple((door, state) for pad, door in rules.pressure_passages
                              if pad == plate and (state := graph.pressure_passage(pad, door)) is not None)
                if (not pairs or graph.pressure_stance(plate) is not True or self._observed_ground is False
                        or any(graph.walk_stance(cell) is not True or blocks._door_walk_support(cell) is not True
                               for cell in coast)):
                    raise _StraightWalkUnsafe
                for door, state in pairs:
                    if graph.pressure_space(plate, door) is not True:
                        raise _StraightWalkUnsafe
                    check_passage_actors((plate, door), origin, end)
                    if door in coast:
                        check_door_panel(door, origin, end)
                    watch = pressure_passages.get((plate, door))
                    if watch is not None:
                        if watch.unsafe:
                            raise _StraightWalkUnsafe
                        watch.proposal = origin, proposal, self._tick if proposal_tick is None else proposal_tick
                        checked_plate = True
                        continue
                    if not route or route[0] != plate:
                        raise _StraightWalkUnsafe
                    if plate not in touching and (acquire or approaching):
                        continue
                    if not acquire:
                        raise _StraightWalkUnsafe
                    click = opened_passages.get(door)
                    if click is not None and (click.restoring or not passage_unchanged(click)):
                        raise _StraightWalkUnsafe
                    action = click.action if click is not None else NavigationPassage(plate, door, state.parts)
                    pad = blocks._wood_pressure_plate(plate)
                    try:
                        watch = _PressurePassageObservation(
                            blocks, action, pad, state, self._pose_generation,
                            partial(pressure_actor_present, plate, door), pressure_contact_at_update,
                            click=click, transfer_click=transfer_pressure_click,
                        )
                    except _PassageClickUnavailable:
                        raise _StraightWalkUnsafe from None
                    watch.proposal = origin, proposal, self._tick
                    pressure_passages[plate, door] = watch
                    passage_cleanup.callback(watch.close)
                    watch.observe_actors()
                    checked_plate = True
            return checked_plate

        def transfer_pressure_click(click, change):
            door = click.action.position
            # The earlier click observer consumes this same update first.
            # Any change before the attributed press invalidates the lease.
            if (opened_passages.get(door) is not click or click.restoring
                    or not click.observation.pressure_changed_from(change, click.revision)):
                return False
            opened_passages.pop(door)
            return True

        def pending_pressure_watch(lease):
            return next((watch for watch in pressure_passages.values() if watch.pending_click is lease), None)

        def pressure_contact_at_update(watch):
            position = self._input_position
            plate = watch.plate.position
            if (self._pose_generation != watch.generation or self._observed_ground is False
                    or self._teleport_pending is not None):
                return False
            if pressure_footprint(plate, position):
                return True
            if watch.proposal is not None:
                before, after, tick = watch.proposal
                # A receipt can be dispatched while the corresponding write
                # still owns the reserved input tick and pose publication is pending.
                return position is before and self._tick == tick + 1 and pressure_footprint(plate, after)
            return False

        def pressure_actor_present(plate, door):
            return passage_actor((plate, door))

        def relinquish_pressure_passage(key, watch):
            watch.close()
            del pressure_passages[key]
            passage_event(watch.action, "external_change")

        def pressure_progress():
            eye = self._input_position
            if eye is None:
                return
            for (plate, door), watch in tuple(pressure_passages.items()):
                if watch.pending_click is not None:
                    continue
                watch.observe_actors()
                if watch.external:
                    if (not watch.unsafe and watch.entered and not any(
                            pressure_footprint(cell, eye) for cell in (plate, door))):
                        relinquish_pressure_passage((plate, door), watch)
                    continue
                if watch.opened and not watch.open_notice:
                    watch.open_notice = True
                    if not watch.original.opened and watch.action.stance == plate:
                        passage_event(watch.action, "opened")
                if watch.opened:
                    watch.entered |= self._foot_cell(eye) == door
                    axis = watch.opened.travel_axis
                    forward = 1 if watch.action.stance[axis] < door[axis] else -1
                    edge = door[axis] + (1 if forward > 0 else 0)
                    if watch.entered and not watch.passed and forward * (eye[axis] - edge) >= _PLAYER_HALF_WIDTH:
                        watch.passed = True
                        passage_event(watch.action, "passed")
                if watch.reset() and not any(pressure_footprint(cell, eye) for cell in (plate, door)):
                    watch.close()
                    del pressure_passages[plate, door]
                    if watch.reports_reset:
                        passage_event(watch.action, "restored")

        async def cross_pressure_passage(watch):
            nonlocal remaining, submitted, release_input, release_walk_height, release_ground_step
            nonlocal ground_contact_pose, ground_contact_position
            plate, door = watch.plate.position, watch.action.position
            exit_cell = tuple(2 * end - start for start, end in zip(plate, door, strict=True))
            corridor = (plate, door, exit_cell)
            if active_plan is None:
                return "unknown"
            keeps_window = exit_cell in active_plan.nodes
            if not keeps_window:
                # The required doorway runout may be a known cell just outside a partial plan.
                dx, _, dz = (b - a for a, b in zip(door, exit_cell, strict=True))
                if (window_origins is None or exit_cell in window_origins or active_plan.status != "partial"
                        or active_plan.endpoint != door or not graph._window_clips_edge(door, exit_cell, dx, dz)
                        or not partial_advances(current_goal, exit_cell)
                        or graph._with_origin(exit_cell).edge(door, exit_cell) is not True):
                    return "unknown"
            if (graph.pressure_runout(exit_cell) is not True
                    or graph.edge(door, exit_cell, bounded=keeps_window) is not True):
                return "unknown"
            level = plate[1]
            contact_pose = self._unreported_ground_pose(blocks)
            tx, tz = exit_cell[0] + .5, exit_cell[2] + .5
            axis = 0 if plate[0] != door[0] else 2
            forward = 1 if plate[axis] < exit_cell[axis] else -1
            edge = door[axis] + (1 if forward > 0 else 0)

            def check_cells(footprint, *, neutral_sprint=False):
                ground = neutral_sprint_motion() if neutral_sprint else self._standard_ground_motion(blocks)
                if (self._pose_generation != watch.generation or self._observed_ground is False
                        or self._teleport_pending is not None or not ground or not set(footprint).issubset(corridor)):
                    raise _StraightWalkUnsafe
                for cell in footprint:
                    if cell == exit_cell:
                        if graph.pressure_runout(cell) is not True:
                            raise _StraightWalkUnsafe
                    elif (graph.walk_stance(cell) is not True or blocks._door_walk_support(cell) is not True
                          or cell == door and not watch.usable_opening()):
                        raise _StraightWalkUnsafe

            def height(x, z, *, neutral_sprint=False):
                footprint = _walking_footprint(level, x, z)
                check_cells(footprint, neutral_sprint=neutral_sprint)
                return level + 1.62 + (1 / 16 if any(map(blocks._walking_carpet, footprint)) else 0)

            def coast(origin, proposal, *, neutral_sprint=False):
                x, y, z = origin
                dx, dz = ((proposal[i] - origin[i]) / (1 - _GROUND_FRICTION) for i in (0, 2))
                end = x + dx, proposal[1], z + dz
                footprint = tuple(_walking_sweep(level, x, z, dx, dz))
                check_cells(footprint, neutral_sprint=neutral_sprint)
                if (abs(y - height(x, z, neutral_sprint=neutral_sprint)) > .001
                        or abs(proposal[1] - height(proposal[0], proposal[2], neutral_sprint=neutral_sprint)) > .001):
                    raise _StraightWalkUnsafe
                if door in footprint:
                    check_door_panel(door, origin, end)
                check_passage_actors((plate, door), origin, end)

            while interrupted() is None:
                pressure_progress()
                if watch.unsafe:
                    return "unknown"
                cleared_door = forward * (self._input_position[axis] - edge) >= _PLAYER_HALF_WIDTH
                if not passage_motion_released() or not (cleared_door or watch.usable_opening()):
                    if not await wait_passage_frame():
                        return "budget"
                    continue
                x, y, z = self._input_position
                recovering = remaining > 0 and recoverable_sprint()
                try:
                    if recovering:
                        await release_sprint(
                            None, {"walk_height": partial(height, neutral_sprint=True)},
                            passage_coast=partial(coast, neutral_sprint=True),
                        )
                        continue
                    if abs(y - height(x, z)) > .001:
                        return "unknown"
                    if (at_center(exit_cell, x, z) and horizontal_speed() < _REST_SPEED
                            and self._foot_cell(self._input_position) == exit_cell):
                        if not keeps_window:
                            if not partial_advances(current_goal, exit_cell):
                                return "unknown"
                            graph.origin = exit_cell
                            window_origins.add(exit_cell)
                        feet = (x, y - 1.62, z)
                        if (contact_pose is not None and contact_pose == self._unreported_ground_pose(blocks)
                                and not watch.external and blocks._level_walk_clearance(feet, feet) is True):
                            ground_contact_pose, ground_contact_position = contact_pose, self._input_position
                        if watch.external and pressure_passages.get((plate, door)) is watch:
                            relinquish_pressure_passage((plate, door), watch)
                        return "confirmed"
                    if remaining <= 0:
                        return "budget"
                    directions = ground_directions(tx - x, tz - z)
                    if directions is None:
                        return "unknown"
                    tick = self._tick
                    try:
                        await send_ground_frame(directions, {"walk_height": height}, coast, None,
                                                passage_validate=coast)
                    finally:
                        if self._tick != tick:
                            release_input = True
                            release_walk_height = height
                            release_ground_step = coast
                except _PassagePlayerBlocked:
                    if not await wait_passage_frame(brake=coast, walk_height=height):
                        return "budget"
                    continue
                except _StraightWalkUnsafe:
                    if remaining > 0 and recoverable_sprint() and not recovering:
                        continue
                    return "unknown"
                submitted += int(max(map(abs, directions)) > .01)
                remaining -= 1
                await asyncio.sleep(.05)
            return "unknown"

        async def execute_pressure_passage(action):
            nonlocal remaining
            key = action.stance, action.position
            watch = pressure_passages.get(key)
            if watch is None:
                return "unknown"
            while interrupted() is None and passage_stance(action.stance, self._input_position):
                pressure_progress()
                if (watch.usable_opening()
                        and graph.edge(action.stance, action.position) is True):
                    await asyncio.sleep(0)
                    return await cross_pressure_passage(watch)
                if watch.unsafe or self._pose_generation != watch.generation:
                    break
                if watch.external:
                    if not await wait_passage_frame():
                        return "budget"
                    continue
                if remaining <= 0:
                    return "budget"
                await send_ground_frame((0., 0.), {}, None, None)
                remaining -= 1
                await asyncio.sleep(.05)
            return "unknown"

        async def settle_pressure_passages():
            nonlocal unrestored_passage
            while interrupted() is None:
                pressure_progress()
                active = tuple(watch for watch in pressure_passages.values() if watch.pending_click is None)
                if not active:
                    return
                if any(watch.unsafe for watch in active):
                    unrestored_passage = "passage_external_change"
                    return
                for watch in active:
                    if watch.external:
                        relinquish_pressure_passage((watch.plate.position, watch.action.position), watch)
                if any(watch.external for watch in active):
                    continue
                if any(pressure_footprint(watch.plate.position, self._input_position) for watch in active):
                    unrestored_passage = "passage_restore_unconfirmed"
                    return
                await asyncio.sleep(.05)

        async def finish_navigation_action(task):
            self._cancel_navigation_edit()
            cancellation = None
            try:
                while not task.done():
                    try:
                        await asyncio.wait((task,))
                    except asyncio.CancelledError as error:
                        cancellation = error
                if not task.cancelled():
                    task.exception()
                if cancellation is not None:
                    raise cancellation
            finally:
                self._navigation_edit = None

        def pressure_plates_idle(door):
            for plate, paired_door in rules.pressure_passages:
                if paired_door == door:
                    state = blocks._wood_pressure_plate(plate)
                    watch = pressure_passages.get((plate, door))
                    if (state is None or state.properties["redstone_signal"]
                            or pressure_actor_present(plate, door) or pressure_footprint(plate, self._input_position)
                            or watch is not None and watch.pending_click is not None and pressure_contact_at_update(watch)):
                        return False
            return True

        async def execute_passage(action, lease=None):
            nonlocal remaining, unrestored_passage
            await asyncio.sleep(0)
            position = action.position
            restoring = lease is not None
            state = lease.opened if restoring else _read_passage(blocks, position)
            if state is None or click_passage is None:
                return "unknown"
            if passage_permission is not None and passage_permission() is False:
                return "rejected"
            if not restoring and (state.opened or state.parts != action.runtime_ids or position in opened_passages):
                return "unknown"
            if restoring and not passage_unchanged(lease):
                return "changed"
            if remaining < 2:
                return "budget"
            if interrupted() is not None:
                return "unknown"
            obstruction = passage_actor((position, *(plate for plate, door in rules.pressure_passages if door == position)))
            if obstruction == "player" or (restoring and obstruction is None and passage_competitor(position)):
                return "player_blocked"
            if obstruction is not None or not pressure_plates_idle(position):
                return "unknown"
            if not restoring and position in shared_passages:
                return "player_blocked" if any(prior.same_passage(state) for prior in shared_passages[position]) else "unknown"
            if not graph.passage_click_allowed(position):
                return "unknown"
            eye = self._input_position
            cell = self._foot_cell(eye)
            if (not passage_stance(cell, eye) or not passage_clear(position, eye)
                    or (not restoring and cell != action.stance)):
                return "unknown"
            hit = _passage_hit(blocks, position, state, eye)
            if hit is None:
                return "unknown"
            owner = asyncio.current_task()
            cancellations = owner.cancelling()
            if restoring:
                watch = lease.observation
            else:
                try:
                    paired_plates = tuple(plate for plate, door in rules.pressure_passages if position == door)
                    watch = _PassageObservation(blocks, position, len(state.parts), passage_permission,
                                                pressure_plates=paired_plates)
                except _PassageClickUnavailable:
                    return "busy"
                passage_cleanup.callback(watch.release)
            revision = watch.revision
            watch.arm(state)
            click_committed = False
            competed = passage_competitor(position)
            b = self.packets.protocol.binding
            competitor_packets = (b.AddPlayerPacket.ID, b.MovePlayerPacket.ID, b.MoveActorAbsolutePacket.ID,
                                  b.MoveActorDeltaPacket.ID, b.UpdatePlayerGameTypePacket.ID)

            def observe_competition(raw):
                nonlocal competed
                if not competed and raw.packet_id in competitor_packets:
                    competed = passage_competitor(position)

            def authorize():
                nonlocal remaining
                if (owner.cancelling() > cancellations or interrupted() is not None or remaining < 2
                        or not dimension_is_current() or not graph.passage_click_allowed(position)
                        or watch.revision != revision or watch.current() != state
                        or self._input_position != eye or not passage_stance(cell, eye)
                        or not passage_clear(position, eye) or passage_actor((position,)) is not None
                        or (restoring and competed)
                        or not pressure_plates_idle(position)
                        or _passage_hit(blocks, position, state, eye) != hit):
                    return False
                if not restoring and not graph.passage_edge_current(
                        action, eye, self._navigation_ascent_start(self._navigation_ascent_boost(blocks))):
                    return False
                if restoring and (pending := pending_pressure_watch(lease)) is not None:
                    pressure_passages.pop((pending.plate.position, position))
                    pending.close()
                watch.submitted = True
                remaining -= 1
                return True

            async def send_and_observe():
                nonlocal remaining, click_committed
                result = await click_passage(hit, authorize, watch)
                if result != "sent":
                    return result
                click_committed = True
                receipt = watch.receipt
                while not receipt.done():
                    if interrupted() is not None:
                        break
                    if not passage_stance(cell, self._input_position):
                        return "unknown"
                    if remaining > 0:
                        # Stock BDS processes the click with a subsequent player input.
                        await self._send_input(False, move_vector=(0., 0.))
                        remaining -= 1
                    if restoring:
                        break
                    # Keep checking footing even after the input budget is exhausted.
                    await asyncio.wait((receipt,), timeout=TICK_PERIOD_NS / 1e9)
                return result

            unsubscribe = self.packets.subscribe_raw(observe_competition)
            task = self._navigation_edit = asyncio.create_task(send_and_observe())
            status = "unknown"
            try:
                await asyncio.wait((task,))
                if not task.cancelled():
                    status = task.result()
            except OSError:
                observed = watch.current()
                if not watch.submitted and (restoring or not state.same_passage(observed) or not observed.opened):
                    raise
            finally:
                try:
                    await finish_navigation_action(task)
                finally:
                    unsubscribe()
                    if restoring:
                        if click_committed and not competed:
                            lease.restoring = True
                            status = "sent"
                        else:
                            if not watch.submitted:
                                watch.disarm()
                            if competed or not passage_unchanged(lease) and watch.opening_still_known():
                                status = "player_blocked"
                    else:
                        receipt = watch.receipt.result() if watch.receipt.done() else None
                        current = watch.current()
                        if receipt is not None and state.matches_toggle(receipt[0]) and click_committed and not competed:
                            after, observed_revision = receipt
                            watch.disarm()
                            opened_passages[position] = _OpenedPassage(action, watch, state, after, observed_revision)
                            status = "confirmed"
                            passage_event(action, "opened")
                        elif current is not None and current.opened and watch.opening_still_known():
                            shared_passages[position] = state, current
                            watch.release()
                            status = "retry"
                            passage_event(action, "external_change")
                        elif watch.submitted:
                            unrestored_passage = "passage_open_unconfirmed"
                            passage_event(action, "open_unknown")
                        else:
                            watch.release()
            if status == "confirmed" and emit_event is not None:
                # Honor cancellation requested by the opened observer before resuming movement.
                await asyncio.sleep(0)
            if status == "unknown" and not watch.submitted and passage_actor((position,)) == "player":
                return "player_blocked"
            return status

        async def restore_passages(*, finishing=False):
            nonlocal unrestored_passage
            for lease in tuple(opened_passages.values()):
                if not lease.restoring and (lease.passed or finishing):
                    pending = pending_pressure_watch(lease)
                    if pending is not None and pressure_contact_at_update(pending):
                        continue
                    position = lease.action.position
                    result = await execute_passage(lease.action, lease)
                    if result == "player_blocked" or (result == "changed" and lease.observation.opening_still_known()):
                        relinquish_passage(lease)
                        continue
                    if result != "sent":
                        changed = not passage_unchanged(lease)
                        opened_passages.pop(position)
                        lease.observation.release()
                        if changed:
                            unrestored_passage = "passage_external_change"
                            passage_event(lease.action, "external_change")
                        else:
                            unrestored_passage = ("passage_restore_permission" if result == "rejected"
                                                  else "passage_restore_unconfirmed")
                            passage_event(lease.action, "restore_unknown")
            finish_passage_restorations()

        async def execute_edit(edit):
            nonlocal remaining, edit_submitted, accepted_level
            tower = edit._tower_landing
            # The stock vertical jump can return to its original floor in 12 frames.
            required_frames = 14 if tower is not None else 2 if edit.kind == "dig" else 1
            if remaining < required_frames or (tower is not None and loop.time() + required_frames * .05 > deadline):
                return outcome("budget")
            protected_digs = rules._resolve_dimensions(dimension).protected_digs

            def dig_is_protected():
                if edit.kind != "dig" or not protected_digs:
                    return False
                if edit.position in protected_digs:
                    return True
                target = blocks._navigation_dig_target(edit.position)
                return target is not None and any(part.position in protected_digs for part in target[1])

            if dig_is_protected():
                return outcome("unreachable")
            owner = asyncio.current_task()
            initial_cancellations = owner.cancelling()
            checked_position = None
            # Deliver a synchronous observer's cancellation before scheduling the edit.
            await asyncio.sleep(0)
            if (result := interrupted()) is not None:
                return result
            start_tick = self._tick
            tower_launch = None
            tower_contact = False
            tower_rest_frames = 0
            tower_pose = None
            tower_origin = None
            tower_sequence = None
            tower_landing = None

            def tower_column_clear(placed=False):
                if _tower_column(blocks, edit.stance, placed=placed) is not True:
                    return False
                x, y, z = edit.stance
                boxes = tuple(self._navigation_placement_boxes(blocks, unresolved_near=edit.position))
                return not any(_placement_blocked((x, level, z), boxes) for level in range(y, y + 4))

            def tower_support():
                state = blocks._observed_2225_block_state(edit.position)
                return (edit_submitted and state is not None and state.name == edit.block_name
                        and tower_column_clear(placed=True))

            def tower_pose_current():
                position = self._input_position
                if (not dimension_is_current() or not can_release_input() or not self._standard_ground_motion(blocks)
                        or self._navigation_ascent_boost(blocks) != 0 or self._teleport_pending is not None
                        or self._ordinary_prediction_pose() != tower_pose or position is None
                        or math.dist(position[::2], tower_origin[::2]) > _POSE_TOLERANCE
                        or self._velocity[0] or self._velocity[2]):
                    return False
                if self._position_sequence == tower_sequence:
                    return True
                grounding = self._server_grounding
                return (grounding is not None and self.position is grounding[2]
                        and grounding[0] >= tower_launch and grounding[1] and tower_support()
                        and self._at_standing_height(tower[1], tolerance=.001))

            def valid_stance():
                position = self._input_position
                if not (owner.cancelling() <= initial_cancellations
                        and dimension_is_current() and not self._stop_requested and not expired()
                        and (follow_wake is None or self._navigation_entity_feet(goal, instances) is not None)
                        and self._can_send_input):
                    return False
                if tower_launch is not None:
                    return tower_pose_current()
                return (self._stationary_mining_pose() is not None
                        and self._teleport_pending is None and self._observed_ground is not False
                        and position is not None and self._foot_cell(position) == edit.stance
                        and self._at_standing_height(edit.stance[1])
                        and at_center(edit.stance, position[0], position[2]) and horizontal_speed() < _REST_SPEED
                        and blocks._flat_stance(edit.stance, allow_vegetation=True) is True
                        and (tower is None or self._observed_ground is True and not any(self._velocity[::2])
                             and self._at_standing_height(edit.stance[1], tolerance=.001)
                             and self._pending_landing is None and self._fall_velocity is None
                             and not self._jump_was_pressed and self._standard_ground_motion(blocks)
                             and self._navigation_ascent_boost(blocks) == 0
                             and self._ordinary_prediction_pose() is not None and tower_column_clear()))

            def validate_edit(owned_request):
                nonlocal edit_proof_stale
                if replacement_plan is not None or edit_proof_stale or not valid_stance():
                    return False
                bounds = search_rules()
                resources = edit_resources(bounds, owned_request)
                if tower_launch is not None:
                    return (self._tower_above_placement(tower) and tower_column_clear()
                            and edit_proof_current(edit_stamp, resolve_search_goal(goal), resources))
                edit_proof_stale = (self._input_position != checked_position
                                    or not edit_proof_current(edit_stamp, resolve_search_goal(goal), resources)
                                    or (proof_eye is not None and self._input_position != proof_eye))
                return not edit_proof_stale and not expired()

            async def refresh_edit():
                nonlocal checked_position, edit_stamp, proof_eye, proof_handoffs, replacement_plan
                if replacement_plan is not None or edit_proof_stale:
                    return False
                while valid_stance():
                    position = self._input_position
                    bounds = search_rules()
                    resources = edit_resources(bounds, None)
                    current_goal = resolve_search_goal(goal)
                    goal_met, _ = graph.check_goal(current_goal, edit.stance, eye=position,
                                                   visibility_standing=visibility_standing)
                    if (goal_met is not True and (proof_eye is None or position == proof_eye)
                            and edit_proof_current(edit_stamp, current_goal, resources)):
                        checked_position = position
                        return not expired()
                    revised = await search_live(edit.stance, current_goal, position, bounds, resources,
                                                resume=proof_handoffs if digs or placements else ())
                    if revised is None:
                        continue
                    plan, stamp, expected_eye, handoffs = revised
                    if goal_met is True or plan.status != "found" or not plan.edits or plan.edits[0] != edit:
                        replacement_plan = revised
                        return False
                    edit_stamp, proof_eye, proof_handoffs = stamp, expected_eye, handoffs
                    checked_position = position
                    return not expired()
                return False

            def mark_submitted(owned_request):
                nonlocal edit_submitted
                needed = 1 if tower_launch is not None else required_frames
                if ((tower_launch is not None and edit_submitted)
                        or remaining - (self._tick - start_tick) < needed or dig_is_protected()
                        or not validate_edit(owned_request)):
                    return False
                # The 2259 entity geometry set is deliberately limited. An
                # unmodelled observed actor near an ordinary support placement
                # cannot establish that the destination is clear.
                if (blocks._protocol == 2259 and edit.kind == "place" and tower is None
                        and _placement_blocked(edit.position, self._navigation_placement_boxes(
                            blocks, unresolved_near=edit.position))):
                    return False
                edit_submitted = True
                return True

            def tower_surface(_x, _z):
                return tower[1] + 1.62 if tower_support() else None

            async def advance_tower(*, takeoff=None, releasing=False):
                nonlocal tower_contact, tower_rest_frames
                room = remaining - (self._tick - start_tick)
                if room <= 0 or not releasing and expired():
                    raise TimeoutError("navigation tower input exhausted")
                launch = tower_launch is None
                if launch and takeoff is None:
                    raise _StraightWalkUnsafe
                if launch and (room < required_frames or loop.time() + required_frames * .05 > deadline):
                    raise TimeoutError("navigation tower cannot reserve a landing")
                if not launch:
                    await asyncio.sleep(.05)
                pose = self._ordinary_prediction_pose()
                origin = self._input_position
                sequence = self._position_sequence
                geometry = tower_support if tower_support() else tower_column_clear

                def check(tick):
                    nonlocal tower_launch, tower_pose, tower_origin, tower_sequence, tower_landing
                    if (self._input_position is not origin or self._ordinary_prediction_pose() != pose
                            or self._position_sequence != sequence or not geometry()
                            or not (tower_pose_current() if releasing else valid_stance())):
                        raise _StraightWalkUnsafe
                    if launch:
                        if not takeoff() or not validate_edit(None):
                            raise _StraightWalkUnsafe
                        tower_launch, tower_pose, tower_origin, tower_sequence = tick, pose, origin, sequence
                        # The original floor is the unplaced jump's fallback. Keep this
                        # obligation even if the writer is interrupted before local commit.
                        tower_landing = self._pending_landing = self._landing_candidate

                try:
                    tick = await self._send_input(False, move_vector=(0., 0.), jump_pressed=launch,
                                                  jump_surface=tower_surface if launch else None,
                                                  landing_target=(edit.stance[1], frozenset({edit.stance[::2]}))
                                                  if launch else None,
                                                  on_transport_send=check)
                except (Exception, asyncio.CancelledError):
                    if launch and tower_launch is not None and self._ordinary_prediction_pose() == tower_pose:
                        # Only a frame admitted by our transport check can owe a jump release.
                        self._jump_was_pressed = True
                    raise
                if tower_pose_current() and tower_support() and self._jump_floor_y is None and (
                        self._at_standing_height(tower[1], tolerance=.001)):
                    tower_contact |= origin[1] > tower[1] + 1.62 or self._position_sequence != tower_sequence
                    if origin == self._input_position and self._velocity == (0., 0., 0.):
                        tower_rest_frames += 1
                return tick

            async def advance(*, takeoff=None):
                if tower is not None:
                    try:
                        return await advance_tower(takeoff=takeoff)
                    except _StraightWalkUnsafe:
                        raise TimeoutError("navigation tower pose or clearance changed") from None
                # Keep the input stream active until the server's receipt. Mining reserves release.
                if remaining - (self._tick - start_tick) <= int(edit.kind == "dig") or expired():
                    raise TimeoutError("navigation edit input exhausted")
                if not valid_stance():
                    raise TimeoutError("navigation edit stance changed")
                return await self._send_input(False, move_vector=(0.0, 0.0))

            if not await refresh_edit():
                return interrupted() or "unknown"
            task = self._navigation_edit = asyncio.create_task(
                apply_edit(edit, valid_stance, validate_edit, mark_submitted, refresh_edit, advance, deadline,
                           record_mining_release),
            )
            try:
                await asyncio.wait((task,))
                if self._server_disconnected and edit_submitted:
                    return outcome("unknown")
                result = interrupted(check_deadline=False)
                if result is not None:
                    return result
                result = task.result()
                if isinstance(result, tuple):
                    status, reason = result
                    return outcome(status, reason=reason)
                if result == "confirmed" and tower is not None:
                    if not (tower_contact and tower_rest_frames >= 2 and tower_pose_current() and tower_support()):
                        return "unknown"
                    if self._pending_landing is tower_landing:
                        self._pending_landing = None
                    accepted_level = tower[1]
                if expired():
                    return outcome("unknown" if edit_submitted else "budget")
                return result
            finally:
                try:
                    await finish_navigation_action(task)
                finally:
                    try:
                        if tower_launch is not None and tower_rest_frames < 2 and can_release_input():
                            for _ in range(2):
                                if remaining <= self._tick - start_tick or not can_release_input():
                                    break
                                try:
                                    async with asyncio.timeout(.1):
                                        try:
                                            await advance_tower(releasing=True)
                                        except _StraightWalkUnsafe:
                                            await self._send_input(False, hold_position=True)
                                except TimeoutError:
                                    break
                    finally:
                        remaining -= self._tick - start_tick

        @asynccontextmanager
        async def release_on_exit(*, sneak_changed=False, budgeted=False, guard=None):
            nonlocal pending_error
            unwinding_error = False
            try:
                yield
                if not sneak_changed and release_input and not release_sneak:
                    await finish_walk_segment()
            except (Exception, asyncio.CancelledError) as error:
                unwinding_error = not isinstance(error, _VisibilityBudgetExhausted) or pending_error is error
                if not sneak_changed and unwinding_error and not isinstance(error, asyncio.CancelledError):
                    pending_error = error
                raise
            finally:
                needs_release = (release_sneak if sneak_changed else
                                 sprint_start is not None or (release_input and not release_sneak))
                if needs_release:
                    try:
                        await release(sneak_changed=sneak_changed, budgeted=budgeted, guard=guard,
                                      planning=(route is None or staging_window) and not legacy
                                      and guard is None and not sneak_changed,
                                      follow_budget_exit=(follow_wake is not None and remaining <= 0 and not unwinding_error
                                                          and guard is None and not sneak_changed and not self._stop_requested))
                    except (Exception, asyncio.CancelledError):
                        if not unwinding_error:
                            raise

        async def descend(source, landing, *, terminal=False, descent_footing=False):
            nonlocal remaining, submitted, release_input, accepted_level, use_ground_velocity, recovery_handoff_used
            previous_descent = self._predicted_descent if descent_footing else None
            buffer = _runout(source, landing)
            path_landing = (grass_path_walking is not None and grass_path_walking()
                            and blocks._dry_grass_path_stance(landing) is True)
            short = blocks._descent_landing(buffer, runout=True) is not True
            x, _, z = self._input_position
            recovery_pose = self._unreported_ground_pose(blocks)
            bounded_handoff = (not terminal and not recovery_handoff_used and isinstance(goal, FootGoal)
                               and rules.max_digs == 0 and rules.max_placements == 0
                               and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages)
                               and active_plan is not None and active_plan.status == "found"
                               and not (active_plan.edits or active_plan.passages or proof_handoffs or terrain_prefix)
                               and certified_handoff is not None and certified_handoff[0] is active_plan
                               and certified_handoff[1] == (source, landing)
                               and recovery_pose is not None and ordinary_departure() is None
                               and all(evidence[-2:] == (search_capabilities(), recovery_pose)
                                       and blocks._navigation_terrain_current(reads)
                                       for _, evidence, reads in certified_handoff[2]))
            direct_stop = not short and (ordinary_land and (terminal or bounded_handoff) and at_center(source, x, z)
                      and (self._observed_ground is not False or descent_footing)
                      and self._standard_ground_motion(blocks)
                      and blocks._short_descent(source, landing, buffer) is True)
            handoff_stop = bool(bounded_handoff and direct_stop)
            recovery_handoff_used |= handoff_stop
            short |= direct_stop or path_landing
            dx, dz = landing[0] - source[0], landing[2] - source[2]
            if ordinary_land and not short and source[1] - landing[1] == 1 and abs(dx) + abs(dz) == 1:
                if (not self._standard_ground_motion(blocks) or self._ordinary_prediction_pose() is None
                        or self._position_sequence == self._external_motion_position_sequence
                        or self._unconfirmed_ground_release_tick is not None
                        or not graph.in_bounds(buffer) or graph.edge(source, landing, allow_ordinary=False) is not True):
                    return abandon("unknown", "edge_unavailable")
                def descent_departure():
                    initial = ordinary_departure()
                    complete_terminal = terminal and isinstance(goal, FootGoal) and active_plan is not None and active_plan.endpoint == landing
                    # Only continue down into the unchanged, already planned suffix.
                    complete_suffix = (not terminal and isinstance(goal, NearXZGoal)
                                       and active_plan is not None and route and route[0] == landing
                                       and route[-1] == active_plan.endpoint)
                    if (initial is not None or not (complete_terminal or complete_suffix)
                            or active_plan is None or active_plan is not plan or active_plan.status != "found"
                            or active_plan.edits or active_plan.passages
                            or proof_handoffs or terrain_prefix
                            or self._unreported_ground_pose(blocks) is None
                            or not reached_cell(source, *self._input_position[::2])
                            or max(map(abs, self._velocity)) >= _REST_SPEED):
                        return initial
                    if not walked_flat_to(source, self.position) and not (
                            complete_suffix and (self._settled_unreported_descent_origin(blocks, source)
                                or _recent_dry_approach(
                                    blocks, source, dry_paced_step, active_plan,
                                    self._unreported_ground_pose(blocks), self._input_position))):
                        return None
                    x, y, z = self._input_position
                    feet = x, y - 1.62, z
                    if (not _walking_footprint(source[1], x, z).issubset({source})
                            or not self._at_standing_height(source[1], tolerance=.001)
                            or blocks._level_walk_clearance(feet, feet) is not True):
                        return None
                    return feet, (self._velocity[0], self._velocity[2])

                launch = _ordinary_launch_pose(blocks, source, descent_departure)
                if (launch is None and active_plan is not None and active_plan.status == "found"
                        and not (active_plan.edits or active_plan.passages or proof_handoffs or terrain_prefix)
                        and self._navigation_supported_drop_start(blocks, source, landing) is not None):
                    # Ordinary axis runout uses the same current supported
                    # input witness as the other ordinary single-step drops.
                    # It does not depend on the kind of the final task goal.
                    if release_input:
                        if not await release(budgeted=True):
                            return outcome("budget")
                        release_input = False
                    if (result := interrupted()) is not None:
                        return result
                    departure = supported_drop_departure(source, landing)
                    launch = (_ordinary_launch_pose(blocks, source, departure)
                              if departure is not None else None)
                    if not isinstance(launch, PlayerSimulationState):
                        return abandon("unknown", "edge_unavailable")
                    edge = _ordinary_step_edge(blocks, landing, "drop", launch, axial_source=source)
                    if not isinstance(edge, _OrdinaryEdge):
                        return abandon("unknown", "edge_unavailable")
                    return await cross_ordinary(edge, landing, axial_source=source, departure=departure,
                                                supported_drop=True)
                if not isinstance(launch, PlayerSimulationState):
                    return abandon("unknown", "edge_unavailable")
                edge = _ordinary_step_edge(blocks, landing, "drop", launch, axial_source=source)
                if not isinstance(edge, _OrdinaryEdge):
                    # The ordinary cell-arrival tolerance can leave too much offset for a drop.
                    # Center using one checked input and its full neutral stop on the upper cell.
                    cx, _, cz = launch.feet_position
                    align_x, align_z = source[0] + .5 - cx, source[2] + .5 - cz
                    if (math.hypot(align_x, align_z) <= .01
                            or not isinstance(_axial_drop_coast(launch, source, landing, upper_only=True), tuple)):
                        return abandon("unknown", "edge_unavailable")
                    yaw = math.atan2(-align_x, align_z)
                    directions = self._ground_target_directions(align_x, align_z, yaw)
                    if directions is None:
                        return abandon("unknown", "edge_unavailable")
                    strafe, forward = directions
                    control = PlayerSimulationControls(strafe=strafe, forward=forward, yaw=math.degrees(yaw))
                    step = _simulate_dry_step(launch, control)
                    if not isinstance(step, PlayerSimulationState):
                        return abandon("unknown", "edge_unavailable")
                    coast = _axial_drop_coast(step, source, landing, upper_only=True)
                    if not isinstance(coast, tuple):
                        return abandon("unknown", "edge_unavailable")
                    end = coast[-1][1] if coast else step
                    if math.hypot(end.feet_position[0] - source[0] - .5, end.feet_position[2] - source[2] - .5) > .01:
                        return abandon("unknown", "edge_unavailable")
                    frames = ((control, step),) + (coast or ((PlayerSimulationControls(), end),))
                    alignment = _OrdinaryEdge("walk", frames, stop_frames=len(frames))
                    if (result := await cross_ordinary(alignment, landing, axial_source=source, departure=descent_departure)) is not None:
                        return result
                    launch = _ordinary_launch_pose(blocks, source, descent_departure)
                    if not isinstance(launch, PlayerSimulationState):
                        return abandon("unknown", "edge_unavailable")
                    edge = _ordinary_step_edge(blocks, landing, "drop", launch, axial_source=source)
                    if not isinstance(edge, _OrdinaryEdge):
                        return abandon("unknown", "edge_unavailable")
                return await cross_ordinary(edge, landing, axial_source=source, departure=descent_departure)
            yaw = math.atan2(-dx, dz)
            lip = 0.5 + _PLAYER_HALF_WIDTH
            clearance = 0.5 - _PLAYER_HALF_WIDTH
            lip_strength = 0.12
            # Reserve space for a complete neutral coast at air drag, even
            # though the first neutral frame normally still has ground drag.
            acceleration = 0.1 * _GROUND_ACCELERATION
            max_step = acceleration * lip_strength / (1 - _GROUND_FRICTION)
            # Continue just beyond whole-body lip clearance before neutral.
            stop_at = lip + (0.075 if direct_stop or path_landing else 0.035)
            margin = 0.005
            side_safe = clearance - margin
            last_safe = 1 + side_safe

            def offsets(pos):
                x, _, z = pos
                x, z = x - source[0] - 0.5, z - source[2] - 0.5
                return x * dx + z * dz, z * dx - x * dz

            def step_limit(along):
                # Still leave one side clearance of overlap on the upper deck
                # before returning to the measured low-speed lip approach.
                fast_step = 0.04
                return fast_step if along + fast_step <= lip - clearance else max_step

            def check_short_step(origin, proposal):
                along, across = offsets(origin)
                end, side = offsets(proposal)
                coast = 0.91 / (1 - 0.91)
                delta = end - along
                min_progress = lip + margin if crossed else -side_safe
                if (abs(side) + abs(side - across) * coast >= side_safe
                        or end + max(0, delta) * coast >= last_safe
                        or end + min(0, delta) * coast <= min_progress
                        or delta > step_limit(along) + 0.00001):
                    raise _StraightWalkUnsafe

            approach_column = (source[0], source[2])
            columns = {(landing[0], landing[2])}
            if not short:
                columns.add((buffer[0], buffer[2]))
            lower_columns = frozenset(columns)
            descent_blocks = blocks if ordinary_land and not path_landing and source[1] - landing[1] == 1 else None
            landing_feet_y = landing[1] - (1 / 16 if path_landing else 0)
            lower_y = landing_feet_y + 1.62
            upper_y = source[1] + 1.62
            entry_tick = self._tick
            step_tick = settle_tick = None
            # Stock BDS can report grounded more than two seconds into this edge.
            deadline = asyncio.get_running_loop().time() + 3.0
            brake = 2 if release_input else 0
            crossed = False
            resting_frames = 0

            while True:
                result = interrupted()
                if result is not None:
                    return result
                if self._teleport_pending is not None and self._tick > entry_tick:
                    return "position_changed"

                x, y, z = self._input_position
                if descent_footing and step_tick is None:
                    # A verified landing can outlive the last airborne correction. Consume its
                    # support only for the next launch and let the new descent own its landing.
                    if (previous_descent is None or self._foot_cell(self._input_position) != source
                            or not at_center(source, x, z) or max(map(abs, self._velocity)) >= _REST_SPEED
                            or self._pending_landing is not None or self._fall_velocity is not None
                            or self._position_sequence == self._external_motion_position_sequence
                            or not self._descent_has_footing(blocks, source[1])
                            or self._predicted_descent is not previous_descent):
                        return abandon("unknown", "edge_unavailable")
                column = (math.floor(x), math.floor(z))
                on_lower = column in lower_columns
                if (not lower_y - 0.05 <= y <= upper_y + 0.05
                        or (not on_lower and (column != approach_column or abs(y - upper_y) > 0.05))):
                    return abandon("unreachable", "position_changed")
                if not on_lower:
                    target = self._navigation_goal(blocks, goal).block_exists if legacy else True
                    status = stance_failure(blocks._flat_stance(source, allow_vegetation=True), target)
                    if status is not None:
                        return abandon(status, "stance_unavailable")
                    off_axis = (abs(x - source[0] - 0.5) if source[0] == landing[0]
                                else abs(z - source[2] - 0.5))
                    if not crossed and off_axis > 0.12:
                        return "position_changed"

                # The launch stance was checked while the player was in the upper column.
                # Do not switch to the low-speed envelope mid-edge if a
                # previously open runout is obstructed during normal descent.
                if short:
                    clear = blocks._short_descent(source, landing, buffer, path_landing=path_landing)
                    if direct_stop and clear is True:
                        clear = blocks._descent_landing(buffer, runout=True)
                else:
                    clear = blocks._descent_landing(buffer, runout=True)
                    if clear is True:
                        clear = graph.edge(source, landing, check_descent_source=False)
                if clear is not True:
                    return abandon("unknown" if clear is None else "unreachable", "edge_unavailable")
                if short:
                    if not self._standard_ground_motion(blocks):
                        return abandon("unknown", "edge_unavailable")
                    progress, lateral = offsets(self._input_position)
                    # A newer pose can supersede the earlier landing correction.
                    if (abs(lateral) >= side_safe or progress >= last_safe
                            or (crossed and progress <= lip + margin)):
                        return abandon("unreachable", "position_changed")
                    if step_tick is None:
                        if not at_center(source, x, z) or (self._observed_ground is False and not descent_footing):
                            return abandon("unknown", "position_changed")
                        use_ground_velocity = True
                    crossed |= progress >= stop_at or y < upper_y - 0.05
                elif on_lower:
                    progress = ((x - source[0] - 0.5) * dx + (z - source[2] - 0.5) * dz)
                    # From a still upper stance, clear the ledge with the whole foot.
                    crossed = (crossed or not use_ground_velocity or y < upper_y - 0.05 or progress >= lip)
                ground_tick = self._ground_correction_tick
                grounded = (ground_tick is not None and step_tick is not None
                            and step_tick <= ground_tick < self._tick
                            and self._input_position == self.position)
                if short:
                    witness = self._server_grounding
                    grounded = False
                    if settle_tick is not None and witness is not None and self._observed_ground is True:
                        tick, on_ground, received, _ = witness
                        along, across = offsets(received)
                        grounded = (settle_tick <= tick < self._tick and on_ground
                                    and abs(received[1] - lower_y) <= 0.05
                                    and lip + margin < along < last_safe and abs(across) < side_safe)
                predicted = self._descent_has_footing(blocks, landing[1])
                descent = self._predicted_descent
                recovering = (descent is not None and descent.blocks is descent_blocks
                              and descent.landing[0] == step_tick and descent.position is not None)
                crossed |= recovering
                # Prediction may keep braking safe, but cannot authorize the recovered suffix.
                ground_confirmed = grounded or (predicted and not handoff_stop)
                if ground_confirmed and crossed and resting_frames >= 2:
                    if on_lower and abs(y - lower_y) <= 0.05 and (
                            not short or horizontal_speed() < _REST_SPEED):
                        accepted_level = landing[1]
                        use_ground_velocity |= predicted and not handoff_stop
                        return None
                    if not on_lower:
                        self._pending_landing = None
                        return "position_changed"
                if remaining <= 0 or asyncio.get_running_loop().time() >= deadline:
                    return outcome("budget")

                if short and step_tick is None and horizontal_speed() >= _REST_SPEED:
                    brake = max(brake, 1)
                forward = not crossed and brake == 0
                if forward:
                    if short:
                        self._set_facing(self._rotation[0], math.degrees(yaw))
                    else:
                        await self.look_at((landing[0] + 0.5, y, landing[2] + 0.5))
                first_step = forward and step_tick is None
                strength = 0.0
                if short and forward:
                    vx, _, vz = self._velocity
                    strength = max(0.0, (step_limit(progress) - (vx * dx + vz * dz)) / acceleration)
                try:
                    tick = await send_input(
                        forward, landing_target=(landing_feet_y, lower_columns) if first_step else None,
                        predict_grounded=first_step and descent_footing,
                        move_vector=(0., strength) if short else None,
                        validate_step=check_short_step if short and not recovering else None,
                        descent_blocks=descent_blocks,
                    )
                except _StraightWalkUnsafe:
                    return abandon("unreachable", "position_changed")
                remaining -= 1
                if forward:
                    if first_step:
                        step_tick = tick
                    release_input = True
                    submitted += 1
                else:
                    brake = max(0, brake - 1)
                    if crossed and settle_tick is None:
                        settle_tick = tick
                    resting_frames += int(crossed)
                    if (crossed and resting_frames >= 2) or (not crossed and brake == 0):
                        release_input = False
                await asyncio.sleep(0.05)

        async def ascend_boosted(source, landing, boost):
            nonlocal remaining, submitted, release_input, accepted_level, use_ground_velocity
            sx, sy, sz = source
            lx, ly, lz = landing
            yaw = math.degrees(math.atan2(sx - lx, lz - sz))
            upper_eye = ly + 1.62
            speed = _JUMP_TAKEOFF_SPEED + _JUMP_BOOST_PER_LEVEL * boost
            stop_at = loop.time() + 2.0
            columns = frozenset({(lx, lz)})
            corridor = {(lx, ly, lz), (sx, ly, sz)}
            flags = self.packets.protocol.binding.ActorFlags

            def observable_pose():
                pose = self._ordinary_prediction_pose()
                if (pose is None or self._teleport_pending is not None
                        or self._position_sequence == self._external_motion_position_sequence
                        or self._sneaking or self._sprint_key or self._sprinting
                        or self._swimming or self._gliding_or_crawling()
                        or any(self._actor_flag(flag) is not False for flag in
                               (flags.RIDING, flags.SWIMMING, flags.SLEEPING,
                                flags.GLIDING, flags.CRAWLING, flags.SNEAKING))):
                    return None
                return self._pose_generation, pose

            def raised_surface(x, z):
                if (lx - _PLAYER_HALF_WIDTH < x < lx + 1 + _PLAYER_HALF_WIDTH
                        and lz - _PLAYER_HALF_WIDTH < z < lz + 1 + _PLAYER_HALF_WIDTH):
                    return upper_eye
                return None

            def feet(eye):
                return eye[0], eye[1] - 1.62, eye[2]

            await asyncio.sleep(0)
            if self._navigation_ascent_boost(blocks) != boost:
                return "edge_unavailable"
            pose = observable_pose()
            if pose is None:
                return abandon("unknown", "position_changed")
            result = interrupted()
            if result is not None:
                return result
            origin = self._input_position
            if (not at_center(source, origin[0], origin[2]) or self._foot_cell(origin) != source
                    or self._observed_ground is not True or not self._at_standing_height(sy, tolerance=.005)
                    or horizontal_speed() >= _REST_SPEED or self._jump_was_pressed or self._fall_velocity is not None):
                return abandon("unknown", "position_changed")
            launch = self._navigation_ascent_start(boost)
            frames = blocks._boosted_ascent_frames(source, landing, speed, start=launch)
            if not frames:
                return abandon("unknown" if frames is None else "unreachable", "edge_unavailable")
            minimum_ticks = len(frames) + _GAP_SETTLE_FRAMES
            if remaining < minimum_ticks or (deadline is not None and loop.time() + minimum_ticks * .05 > deadline):
                return outcome("budget")

            revision = blocks._navigation_revision
            launch_tick = contact_tick = None
            sequence = self._position_sequence
            proposal = origin
            silent_launch = gap_prediction_stamp() if origin == self.position and horizontal_speed() == 0 else None
            silent_contact = False
            settled_frames = 0
            landed = False
            frame = 0

            def evidence_failure():
                nonlocal revision
                if observable_pose() != pose:
                    return "unknown", "position_changed"
                current_boost = self._navigation_ascent_boost(blocks)
                if current_boost != boost and (current_boost != 0 or self._gap_jump_allowed is None
                                              or not self._gap_jump_allowed()):
                    return "unknown", "edge_unavailable"
                if blocks._navigation_revision != revision:
                    updated = blocks._boosted_ascent_frames(source, landing, speed, start=launch)
                    if updated != frames:
                        status = "unknown" if updated is None else "unreachable"
                        return status, "edge_unavailable"
                    revision = blocks._navigation_revision
                return None

            def discard_prediction():
                nonlocal use_ground_velocity
                if launch_tick is not None:
                    if self._jump_start_tick == launch_tick:
                        self._finish_jump()
                    use_ground_velocity = False

            def check_step(start_eye, end_eye):
                nonlocal proposal
                support = blocks._flat_stance(landing)
                extra = blocks._stance_air(blocks.observed_block((lx, ly - 1, lz), layer=1))
                sweep = blocks._flight_clearance(feet(start_eye), feet(end_eye), swept_bounds=True)
                if False in (support, extra, sweep):
                    raise _StraightWalkUnsafe("unreachable")
                if None in (support, extra, sweep):
                    raise _StraightWalkUnsafe("unknown")
                if (not _walking_footprint(ly, end_eye[0], end_eye[2]).issubset(corridor)
                        or launch_tick is not None and self._jump_floor_y is None
                        and raised_surface(end_eye[0], end_eye[2]) is None):
                    raise _StraightWalkUnsafe("unreachable")
                proposal = end_eye

            try:
                while True:
                    if launch_tick is not None and (failure := evidence_failure()) is not None:
                        discard_prediction()
                        return abandon(*failure)
                    if (result := interrupted()) is not None:
                        return result
                    if self._position_sequence != sequence:
                        grounding = self._server_grounding
                        if (grounding is None or self._position_observation.source != "CorrectPlayerMovePrediction"
                                or grounding[2] != self._input_position):
                            discard_prediction()
                            return abandon("unknown", "position_changed")
                        tick, on_ground, (x, y, z), _ = grounding
                        if (not on_ground or contact_tick is None or tick < contact_tick or abs(y - upper_eye) > .005
                                or raised_surface(x, z) is None or math.hypot(x - proposal[0], z - proposal[2]) > .15):
                            discard_prediction()
                            return abandon("unreachable", "position_changed")
                        landed = True
                        sequence = self._position_sequence
                    if landed and self._foot_cell(self._input_position) == landing:
                        accepted_level = ly
                        use_ground_velocity = True
                        return None
                    if silent_launch is not None and gap_prediction_stamp() != silent_launch:
                        silent_launch = None
                    x, y, z = self._input_position
                    resting = (silent_launch is not None and silent_contact and self._jump_floor_y is None
                               and self._fall_velocity is None and y == upper_eye and horizontal_speed() < _REST_SPEED
                               and _walking_footprint(ly, x, z) == {landing})
                    if (resting and settled_frames == _GAP_SETTLE_FRAMES and self._pending_landing is not None
                            and self._pending_landing[0] == launch_tick):
                        self._pending_landing = None
                        accepted_level = ly
                        use_ground_velocity = True
                        release_input = False
                        return None
                    if remaining <= 0 or loop.time() >= stop_at:
                        return outcome("budget")

                    jump = launch_tick is None
                    forward = not landed and frame < len(frames) and frames[frame]
                    descending = launch_tick is not None and self._jump_start_tick == launch_tick and self._jump_velocity < 0
                    self._set_facing(self._rotation[0], yaw)
                    tick = await send_input(
                        False, move_vector=(0., float(forward)), jump_pressed=jump,
                        jump_surface=raised_surface if jump else None,
                        landing_target=(ly, columns) if jump else None,
                        _ascent_takeoff_speed=speed if jump else None, validate_step=check_step,
                    )
                    remaining -= 1
                    frame += 1
                    if jump:
                        launch_tick = tick
                        used_ascents.add((source, landing))
                        release_input = True
                    elif forward:
                        submitted += 1
                    if descending and raised_surface(proposal[0], proposal[2]) is not None:
                        if contact_tick is None and abs(proposal[1] - upper_eye) <= .15:
                            contact_tick = tick
                        if proposal[1] == upper_eye and self._input_position is proposal and self._jump_floor_y is None:
                            silent_contact = True
                    settled_frames = settled_frames + 1 if resting and not forward else 0
                    await asyncio.sleep(0.05)
            except _StraightWalkUnsafe as error:
                discard_prediction()
                return abandon(str(error), "edge_unavailable")
            except asyncio.CancelledError:
                if launch_tick is not None and (self._position_sequence != sequence or evidence_failure() is not None):
                    discard_prediction()
                raise

        async def ascend(source, landing, *, descent_footing=False, transition_tick):
            boost = self._navigation_ascent_boost(blocks)
            if boost is None or boost != graph.ascent_jump_boost:
                return "edge_unavailable"
            if boost:
                return await ascend_boosted(source, landing, boost)

            async def submit(forward, *, jump, surface, release_after):
                nonlocal remaining, submitted, release_input
                tick = await send_input(
                    forward, jump_pressed=jump, jump_surface=surface if jump else None,
                    landing_target=(landing[1], frozenset({(landing[0], landing[2])})) if jump else None,
                )
                # Account only after the existing sender returns, not as a server receipt.
                remaining -= 1
                if jump:
                    used_ascents.add((source, landing))
                elif forward:
                    submitted += 1
                if release_after is not None:
                    release_input = release_after
                return tick

            return await ascend_ordinary(source, landing, submit, transition_tick=transition_tick,
                                         descent_footing=descent_footing, release_pending=release_input)

        async def ascend_ordinary(source, landing, submit, *, transition_tick, descent_footing, release_pending):
            sx, sy, sz = source
            lx, ly, lz = landing
            dx, dz = lx - sx, lz - sz
            lower_eye, upper_eye = sy + 1.62, ly + 1.62
            entry_tick = self._tick
            deadline = asyncio.get_running_loop().time() + 2.0
            brake = 2 if release_pending else 0
            jump_tick = None
            advancing = False
            braking_at_edge = False
            resting_frames = 0

            def raised_surface(x, z):
                if (lx - _PLAYER_HALF_WIDTH < x < lx + 1 + _PLAYER_HALF_WIDTH
                        and lz - _PLAYER_HALF_WIDTH < z < lz + 1 + _PLAYER_HALF_WIDTH
                        and blocks._stance_support((lx, ly - 1, lz)) is True):
                    return upper_eye
                return None

            while True:
                result = interrupted()
                if result is not None:
                    return result
                if self._teleport_pending is not None and self._tick > entry_tick:
                    return "position_changed"
                x, y, z = self._input_position
                column = (math.floor(x), math.floor(z))
                lateral = x - sx - 0.5 if dz else z - sz - 0.5
                progress = (x - sx - 0.5) * dx + (z - sz - 0.5) * dz
                # Keep the 0.6-wide body within the two checked columns.
                if (abs(lateral) > 0.20 or not -0.20 <= progress <= 1.20
                        or not lower_eye - 0.05 <= y <= upper_eye + 0.30):
                    return abandon("unreachable", "position_changed")
                target = self._navigation_goal(blocks, goal).block_exists if legacy else True
                status = stance_failure(graph.edge(source, landing), target)
                if status is not None:
                    return abandon(status, "edge_unavailable")

                ground_tick = self._ground_correction_tick
                if (jump_tick is not None and ground_tick is not None
                        and jump_tick <= ground_tick < self._tick and self._input_position == self.position):
                    if abs(y - upper_eye) > 0.05 or raised_surface(x, z) is None:
                        return abandon("unreachable", "position_changed")
                    if column == (lx, lz):
                        grounding = self._server_grounding
                        if (grounding is None or grounding[0] < transition_tick or not grounding[1]
                                or self._input_position is not grounding[2]):
                            grounding = None
                        return _OrdinaryAscentLanding(landing, ground_tick, grounding)
                if remaining <= 0 or asyncio.get_running_loop().time() >= deadline:
                    return outcome("budget")

                jump = jump_tick is None and brake == 0
                if jump:
                    if not at_center(source, x, z):
                        return "position_changed"
                    launch = self._input_position
                    await self.look_at((lx + 0.5, y, lz + 0.5))
                    if self._navigation_ascent_boost(blocks) != 0:
                        return "edge_unavailable"
                    if descent_footing:
                        # The previous descent can establish contact even when BDS sends no grounded correction.
                        if self._input_position is not launch:
                            return "position_changed"
                        if not self._descent_has_footing(blocks, sy) or horizontal_speed() >= _REST_SPEED:
                            return abandon("unknown", "edge_unavailable")
                        status = stance_failure(graph.edge(source, landing), target)
                        if status is not None:
                            return abandon(status, "edge_unavailable")
                # Under a qualified low roof, brake once the whole body clears the lip.
                roof = (lx, ly + 2, lz)
                brake_progress = 0.5 + _PLAYER_HALF_WIDTH if blocks._ascent_low_roof(roof) is True else 0.7
                next_pulse = False
                if (not braking_at_edge and not legacy and not descent_footing
                        and isinstance(original_goal, FootGoal) and original_goal.position == landing
                        and advancing and jump_tick is not None and column == (lx, lz)
                        and self._jump_floor_y is None and abs(y - upper_eye) <= .005
                        and self._observed_ground is True
                        and self._navigation_ascent_boost(blocks) == 0 and self._standard_ground_motion(blocks)
                        and all(blocks._stance_air(blocks.observed_block(roof, layer=layer)) is True
                                for layer in (0, 1))
                        and all(blocks._dry_full_support(cell, ordinary_friction=True) is True
                                for cell in ((sx, sy - 1, sz), (lx, ly - 1, lz)))):
                    # The legacy ascent proposes a fixed .09 step, not a stop-distance estimate.
                    yaw = math.radians(self._rotation[1])
                    next_pulse = progress + .09 * (-dx * math.sin(yaw) + dz * math.cos(yaw)) >= brake_progress
                braking_at_edge = (braking_at_edge or progress >= brake_progress or next_pulse
                                   or (advancing and y < upper_eye - 0.0001))
                # From rest, gain the ledge's height before applying forward input.
                forward = (jump_tick is not None and not jump and not braking_at_edge
                           and (advancing or y >= upper_eye))
                release_after = None
                if jump or forward:
                    release_after = True
                elif jump_tick is None:
                    release_after = brake > 1
                elif braking_at_edge and resting_frames >= 1:
                    release_after = False
                tick = await submit(forward, jump=jump, surface=raised_surface, release_after=release_after)
                if jump:
                    jump_tick = tick
                elif forward:
                    advancing = True
                elif jump_tick is None:
                    brake -= 1
                elif braking_at_edge:
                    resting_frames += 1
                await asyncio.sleep(0.05)

        async def descend_stone_ledge(source, landing):
            nonlocal remaining, submitted, release_input, accepted_level, use_ground_velocity
            sx, sy, sz = source
            lx, ly, lz = landing
            dx, dz = lx - sx, lz - sz
            yaw = math.degrees(math.atan2(-dx, dz))
            lower_eye, upper_eye = ly + 1.62, sy + 1.62
            wire_eye = float(self.packets.protocol.binding.Vec3(y=upper_eye).y)
            wire_step = math.ldexp(1.0, math.frexp(wire_eye)[1] - 24)
            low_columns = frozenset((lx + i * dx, lz + i * dz) for i in range(3))
            entry_tick = self._tick
            step_tick = air_tick = None
            failed_landing = False
            forward_frames = settled_frames = 0
            settled_at = None

            def progress(position):
                return (position[0] - sx - 0.5) * dx + (position[2] - sz - 0.5) * dz

            def in_corridor(position):
                x, y, z = position
                lateral = x - sx - 0.5 if dz else z - sz - 0.5
                return (abs(lateral) <= 0.20 and -0.20 <= progress(position) <= 3.20
                        and lower_eye - 0.05 <= y <= upper_eye + 0.05)

            def on_low_platform(position):
                return position is not None and (math.floor(position[0]), math.floor(position[2])) in low_columns

            def landed(position):
                # Keep the whole footprint past the lip and within the three low columns.
                return (position is not None and in_corridor(position)
                        and progress(position) >= 0.5 + _PLAYER_HALF_WIDTH
                        and abs(position[1] - lower_eye) <= 0.05)

            def observe_descent(tick, on_ground, position, vertical_delta):
                nonlocal air_tick, failed_landing
                if tick is None or step_tick is None or tick < step_tick:
                    return
                if on_ground:
                    if air_tick is not None and not landed(position):
                        failed_landing = True
                elif (vertical_delta < 0 and in_corridor(position) and on_low_platform(position)
                      and position[1] < upper_eye - 0.05):
                    air_tick = tick

            self._observe_travel_position = observe_descent
            try:
                while True:
                    result = interrupted()
                    if result is not None:
                        return result
                    if self._teleport_pending is not None and self._tick > entry_tick:
                        use_ground_velocity = True
                        return "position_changed"
                    if failed_landing:
                        return abandon("unreachable", "position_changed")
                    status = stance_failure(graph.edge(source, landing), self._standard_ground_motion(blocks))
                    if status is not None:
                        return abandon(status, "edge_unavailable")

                    x, y, z = self._input_position
                    if step_tick is None:
                        if (remaining < _STONE_DROP_MIN_TICKS
                                or (deadline is not None and loop.time() + _STONE_DROP_MIN_TICKS * 0.05 > deadline)):
                            return outcome("budget")
                        observed = self.position
                        # Stock BDS need not echo ordinary flat walking. A replan or any new
                        # server position discards the previous walk's authority at the lip.
                        walked_here = source != plan.nodes[0] and observed is walk_origin
                        if (not self._at_standing_height(sy) or self._observed_ground is False or observed is None
                                or not at_center(source, x, z)
                                or (not walked_here and not at_center(source, observed[0], observed[2]))
                                or max(abs(self._velocity[0]), abs(self._velocity[2])) >= _REST_SPEED
                                or y != observed[1]
                                or (self._ground_correction_tick is None and abs(y - wire_eye) > wire_step)):
                            return abandon("unknown", "edge_unavailable")
                        if self._teleport_pending is not None or self._jump_was_pressed:
                            await send_input(False, move_vector=(0.0, 0.0))
                            remaining -= 1
                            await asyncio.sleep(0.05)
                            continue
                        self._set_facing(self._rotation[0], yaw)
                        # Accept corrections during the write, and consume them only after it succeeds.
                        step_tick = self._tick
                        step_tick = await send_input(True, landing_target=(ly, low_columns))
                        use_ground_velocity = False
                        release_input = True
                        forward_frames = 1
                        remaining -= 1
                        submitted += 1
                        await asyncio.sleep(0.05)
                        continue

                    if not in_corridor(self._input_position):
                        return abandon("unreachable", "position_changed")
                    grounding = self._server_grounding
                    if (air_tick is not None and grounding is not None and grounding[1]
                            and air_tick < grounding[0] < self._tick):
                        if self._observed_ground is True and landed(self.position) and self._input_position == self.position:
                            if self.position != settled_at:
                                settled_at, settled_frames = self.position, 0
                            if settled_frames >= _STONE_DROP_SETTLE_FRAMES:
                                accepted_level = ly
                                release_input = False
                                use_ground_velocity = True
                                return None
                        else:
                            settled_at, settled_frames = None, 0
                    else:
                        settled_at, settled_frames = None, 0

                    if remaining <= 0:
                        return outcome("budget")
                    forward = (air_tick is None and forward_frames < _STONE_DROP_FORWARD_FRAMES
                               and progress(self._input_position) < 0.5 + _PLAYER_HALF_WIDTH
                               and y >= upper_eye - 0.05)
                    if forward:
                        self._set_facing(self._rotation[0], yaw)
                    await send_input(forward)
                    remaining -= 1
                    if forward:
                        forward_frames += 1
                        submitted += 1
                    elif settled_at is not None:
                        settled_frames += 1
                    await asyncio.sleep(0.05)
            finally:
                self._observe_travel_position = None

        async def climb_ladder(source, landing):
            nonlocal remaining, submitted, release_input, accepted_level, use_ground_velocity, ladder_deck
            sx, sy, sz = source
            lx, ly, lz = landing
            dx, dz = (lx - sx) // _LADDER_STRIDE, (lz - sz) // _LADDER_STRIDE
            ladder_x, ladder_z = sx + _LADDER_APPROACH * dx, sz + _LADDER_APPROACH * dz
            heading = math.degrees(math.atan2(-dx, dz))
            bottom_eye, top_eye = sy + 1.62, ly + 1.62
            wire_eye = float(self.packets.protocol.binding.Vec3(y=bottom_eye).y)
            wire_step = math.ldexp(1.0, math.frexp(wire_eye)[1] - 24)
            wire_top = float(self.packets.protocol.binding.Vec3(y=top_eye).y)
            deck_eye = wire_top - math.ldexp(1.0, math.frexp(wire_top)[1] - 24)
            forward_limit = 38 + 5 * (ly - sy)
            entry_tick = self._tick
            deck = ()
            first_tick = last_forward_tick = brake_tick = rise_tick = crest_tick = None
            grounded_at = None
            grounded_tick = None
            fall_sample = fall_velocity = None
            departed = False
            forward_frames = neutral_frames = settled_frames = 0
            settled_at = None

            def progress(position):
                return (position[0] - ladder_x - 0.5) * dx + (position[2] - ladder_z - 0.5) * dz

            def in_lane(position):
                lateral = position[0] - ladder_x - 0.5 if dz else position[2] - ladder_z - 0.5
                return (abs(lateral) <= 0.20 and -_LADDER_APPROACH - 0.20 <= progress(position)
                        <= len(deck) + 0.5 - _PLAYER_HALF_WIDTH)

            def over_deck(position):
                return position is not None and in_lane(position) and progress(position) >= 0.5 + _PLAYER_HALF_WIDTH

            def on_deck(position):
                return over_deck(position) and abs(position[1] - top_eye) <= 0.05

            def in_travel(position):
                return in_lane(position) and bottom_eye - 0.05 <= position[1] <= top_eye + 0.35

            def check_step(_origin, proposal):
                if not in_travel(proposal):
                    raise _StraightWalkUnsafe

            def deck_height(height, x, z):
                if not over_deck((x, height, z)):
                    raise _StraightWalkUnsafe
                return height

            def forget_ground():
                nonlocal grounded_at, grounded_tick, settled_at, settled_frames
                grounded_at = grounded_tick = settled_at = None
                settled_frames = 0

            def observe_climb(tick, on_ground, position, vertical_delta):
                nonlocal rise_tick, crest_tick, grounded_at, grounded_tick, departed
                if first_tick is None or (tick is not None and tick < first_tick):
                    return
                along = progress(position)
                # The verified backing begins half a block past the ladder's center.
                # Only the observed footing may establish that the player cleared it.
                if not in_travel(position) or (along > 0.5 - _PLAYER_HALF_WIDTH and position[1] < deck_eye):
                    departed = True
                    return
                if crest_tick is not None and position[1] < top_eye - 0.05:
                    rise_tick = crest_tick = None
                    forget_ground()
                if tick is None:
                    # A position report can invalidate a landing, but cannot confirm it.
                    if on_ground and not on_deck(position):
                        rise_tick = crest_tick = None
                    anchor = settled_at if settled_at is not None else grounded_at
                    if anchor is not None and (on_ground is False or not on_deck(position)
                                               or math.dist(position, anchor) > _LADDER_SETTLE_DISTANCE):
                        forget_ground()
                    return
                if on_ground:
                    if rise_tick is not None and not on_deck(position):
                        departed = True
                    if (rise_tick is not None and tick > (crest_tick if crest_tick is not None else rise_tick)
                            and on_deck(position)):
                        if settled_at is not None and math.dist(position, settled_at) > _LADDER_SETTLE_DISTANCE:
                            forget_ground()
                        grounded_at, grounded_tick = position, tick
                    else:
                        forget_ground()
                else:
                    forget_ground()
                    if abs(along) <= 0.20:
                        if (rise_tick is None and vertical_delta > 0
                                and bottom_eye + 0.05 < position[1] < top_eye - 0.05):
                            rise_tick = tick
                        elif rise_tick is not None and position[1] >= top_eye - 0.05:
                            # A correction near the crest can arrive on either side of the peak.
                            crest_tick = tick

            self._observe_travel_position = observe_climb
            try:
                while True:
                    result = interrupted()
                    if result is not None:
                        return result
                    if self._teleport_pending is not None and self._tick > entry_tick:
                        use_ground_velocity = True
                        return "position_changed"
                    if departed:
                        return abandon("unreachable", "position_changed")
                    status = stance_failure(graph.ladder_edge(source, landing), self._standard_ground_motion(blocks))
                    if status is not None:
                        return abandon(status, "edge_unavailable")
                    deck = graph.ladder_deck(landing, dx, dz)
                    predicted = self._input_position
                    x, y, z = predicted
                    if first_tick is None:
                        reserved = forward_limit + _LADDER_NEUTRAL_FRAMES
                        if remaining < reserved or (deadline is not None and loop.time() + reserved * 0.05 > deadline):
                            return outcome("budget")
                        observed = self.position
                        if (not self._at_standing_height(sy) or self._observed_ground is False or observed is None
                                or not at_center(source, x, z)
                                or (not at_center(source, observed[0], observed[2]) and not walked_flat_to(source, observed))
                                or max(abs(self._velocity[0]), abs(self._velocity[2])) >= _REST_SPEED
                                or y != observed[1]
                                or (self._ground_correction_tick is None and abs(y - wire_eye) > wire_step
                                    # A 2259 Respawn eye coordinate can differ from the plane's
                                    # rounded wire height by several ULPs. Accept only the existing
                                    # independently proved, stationary dry origin; do not infer ground.
                                    and not (blocks._protocol == 2259
                                             and self._settled_unreported_descent_origin(blocks, source)))):
                            return abandon("unknown", "edge_unavailable")
                        if self._teleport_pending is not None or self._jump_was_pressed:
                            await send_input(False)
                            remaining -= 1
                            await asyncio.sleep(0.05)
                            continue
                        first_tick = self._tick
                        use_ground_velocity = False
                    elif not in_travel(predicted):
                        return abandon("unreachable", "position_changed")

                    # The last forward frame's landing may arrive on either side of the first neutral send.
                    confirmed_deck = (grounded_tick is not None and last_forward_tick is not None
                                      and grounded_tick >= last_forward_tick and self._observed_ground is True
                                      and on_deck(self.position) and on_deck(predicted))
                    observed_landing = brake_tick is not None and confirmed_deck
                    projected_landing = (fall_sample is not None and self._server_grounding is fall_sample
                                         and self.position is fall_sample[2] and self._observed_ground is False
                                         and crest_tick is not None and y == top_eye and over_deck(predicted))
                    if observed_landing or projected_landing:
                        if settled_at is None:
                            settled_at, settled_frames = self.position, 0
                        if settled_frames >= _LADDER_SETTLE_FRAMES and horizontal_speed() < _REST_SPEED:
                            if projected_landing:
                                # Keep the server's correction intact. Only this
                                # action can walk on the verified collision plane.
                                ladder_deck = (ly, deck, fall_sample, self._pose_generation, None)
                                self._pending_landing = None
                            accepted_level = ly
                            release_input = False
                            use_ground_velocity = True
                            return None
                    else:
                        settled_at, settled_frames = None, 0
                    if remaining <= 0:
                        return outcome("budget")
                    if neutral_frames >= _LADDER_NEUTRAL_FRAMES:
                        return abandon("unknown", "edge_unavailable")

                    forward = (brake_tick is None and not confirmed_deck and forward_frames < forward_limit
                               and progress(predicted) < _LADDER_RELEASE_PROGRESS)
                    if forward and y >= deck_eye:
                        # Reserve the full footprint after this frame and a neutral coast.
                        grounded = self._observed_ground is not False
                        drag = _GROUND_FRICTION if grounded else _AIR_FRICTION
                        speed = max(0.0, self._velocity[0] * dx + self._velocity[2] * dz)
                        speed += _manual_acceleration(self._movement_speed, grounded, False)
                        coast = speed / (1 - drag)
                        forward = progress(predicted) + coast <= len(deck) + 0.5 - _PLAYER_HALF_WIDTH
                    if forward:
                        self._set_facing(0.0, heading)
                    elif brake_tick is None:
                        brake_tick = self._tick
                    walk_height = None
                    ground = self._server_grounding
                    if (not forward and crest_tick is not None and ground is not None
                            and ground[0] >= brake_tick and ground[0] > crest_tick
                            and not ground[1] and self._observed_ground is False
                            and ground[2] is self.position and ground[2][1] > top_eye
                            and ground[3][1] < 0 and over_deck(self.position)
                            and y > top_eye and over_deck(predicted)):
                        if fall_sample is not ground:
                            fall_sample, fall_velocity = ground, ground[3][1]
                        # Finish the observed fall onto the checked deck. The
                        # proposal does not replace the grounded correction.
                        height, fall_velocity = _jump_step(y, top_eye, fall_velocity)
                        walk_height = partial(deck_height, height)
                    # Ordinary forward input uses the corrected horizontal velocity.
                    try:
                        tick = await send_input(False, move_vector=(0.0, float(forward)), validate_step=check_step,
                                                walk_height=walk_height,
                                                landing_target=(ly, frozenset((x, z) for x, _, z in deck))
                                                if forward_frames == 0 else None)
                    except _StraightWalkUnsafe:
                        return abandon("unreachable", "position_changed")
                    remaining -= 1
                    if forward:
                        last_forward_tick = tick
                        forward_frames += 1
                        submitted += 1
                        release_input = True
                    else:
                        neutral_frames += 1
                        if neutral_frames >= 2:
                            release_input = False
                        if settled_at is not None:
                            settled_frames += 1
                    await asyncio.sleep(0.05)
            finally:
                self._observe_travel_position = None

        async def descend_ladder(source, landing):
            nonlocal remaining, submitted, release_input, release_sneak, accepted_level, use_ground_velocity
            nonlocal ladder_deck
            ladder = _ladder_descent_geometry(source, landing)
            sx, sy, sz = source
            ly = landing[1]
            yaw = math.atan2(-ladder.dx, ladder.dz)
            heading = math.degrees(yaw)
            align_x, align_z = sx + 0.5 + 0.28 * ladder.dx, sz + 0.5 + 0.28 * ladder.dz
            exit_edge = 1 - _LADDER_STRIDE
            top_eye, bottom_eye = sy + 1.62, ly + 1.62
            rung_columns = frozenset({(ladder.rung_x, ladder.rung_z)})
            rung_cell, apron = ladder.at(0, ly), ladder.at(-1, ly)
            step_cells = (rung_cell, apron)
            phase, frames = "align", 0
            hold_tick = lower_tick = step_tick = None
            floor_sample = None
            hold_height = first_lowering = last_lowering = None
            last_lowering_tick = None
            lowering_step = 0.0
            grounded = invalidated = owns_sneak = step_submitted = False

            def observed_floors(cells):
                return tuple(blocks.observed_block((x, y - 1, z), layer=layer)
                             for x, y, z in cells for layer in (0, 1))

            def stage(next_phase):
                nonlocal phase, frames
                phase, frames = next_phase, 0

            def in_rung(position):
                x, y, z = position
                lateral, forward = ladder.offsets(x, z)
                return (abs(lateral) <= 0.18 and 0.06 <= forward <= 0.62
                        and bottom_eye < y < top_eye - 0.03)

            def at_base(position):
                x, y, z = position
                lateral, forward = ladder.offsets(x, z)
                return (abs(lateral) <= 0.18 and 0 <= forward <= 0.65
                        and abs(y - bottom_eye) < 0.04 and _block_column(x, z) in rung_columns)

            def on_step_cells(position):
                x, y, z = position
                lateral, forward = ladder.offsets(x, z)
                # Keep the body on the exposed half of the rung and its adjacent floor.
                return (abs(y - bottom_eye) < 0.04 and abs(lateral) <= 0.18 and forward <= 0.5
                        and _walking_footprint(ly, x, z).issubset(step_cells))

            def at_bottom(position):
                return at_base(position) or (step_tick is not None and on_step_cells(position))

            def check_step_off(origin, proposal, *, driving=False):
                nonlocal step_tick
                coast_x = (proposal[0] - origin[0]) / (1 - _AIR_FRICTION)
                coast_z = (proposal[2] - origin[2]) / (1 - _AIR_FRICTION)
                coast_end = (origin[0] + coast_x, proposal[1], origin[2] + coast_z)
                if (not _dry_cruise_floor(blocks, ladder.at(0, ly - 1)) or not dry_cruise_stance(apron)
                        or not on_step_cells(origin) or not on_step_cells(coast_end)
                        or not set(_walking_sweep(ly, origin[0], origin[2], coast_x, coast_z)).issubset(step_cells)):
                    raise _StraightWalkUnsafe
                if driving and step_tick is None:
                    step_tick = self._tick

            def floor_sample_is_current():
                descent, generation, pose_revision, floors = floor_sample
                return (self._server_grounding is descent and self.position is descent[2]
                        and self._observed_ground is False and self._pose_generation == generation
                        and self._prediction_pose_revision == pose_revision and observed_floors(step_cells) == floors)

            def stepped_onto_apron(position):
                nonlocal ladder_deck
                descent, generation, pose_revision, _ = floor_sample
                vx, vy, vz = self._velocity
                x, y, z = position
                if (vy or abs(y - bottom_eye) > .001
                        or any(cell != apron for cell in _walking_sweep(
                            ly, x, z, vx / (1 - _AIR_FRICTION), vz / (1 - _AIR_FRICTION)))):
                    return False

                # Continue on the checked apron and the dry flat prefix of this plan.
                deck = [ladder.at(step, ly) for step in range(-1, -_LADDER_STRIDE, -1)]
                if not all(map(dry_cruise_stance, deck)):
                    return False
                for cell in islice(route, 1, None):
                    if (cell[1] != ly or graph._ladder_deck_cell(cell) is not True or not dry_cruise_stance(cell)
                            or sum(abs(a - b) for a, b in zip(cell, deck[-1])) != 1):
                        break
                    deck.append(cell)
                checked_cells = (rung_cell, *deck)
                checked_floors = observed_floors(checked_cells)
                revision = blocks._navigation_revision
                valid = True

                def still_supported():
                    nonlocal revision, valid
                    if not dimension_is_current() or self._prediction_pose_revision != pose_revision:
                        return False
                    if valid and revision != blocks._navigation_revision:
                        valid = (observed_floors(checked_cells) == checked_floors
                                 and all(graph._ladder_deck_cell(cell) is True for cell in deck))
                        revision = blocks._navigation_revision
                    return valid

                # This witness belongs to this navigation action. The last raw position and
                # grounding remain the actual ladder correction until another report arrives.
                ladder_deck = (ly, deck, descent, generation, still_supported)
                return True

            def observe(tick, on_ground, position, vertical_delta):
                nonlocal hold_height, first_lowering, last_lowering, grounded, invalidated
                nonlocal last_lowering_tick, lowering_step
                if invalidated or hold_tick is None or (tick is not None and tick < hold_tick):
                    return
                if lower_tick is None or (tick is not None and tick < lower_tick):
                    if tick is None:
                        if hold_height is not None and (on_ground is True or not in_rung(position)):
                            invalidated = True
                    elif on_ground or not in_rung(position):
                        invalidated = True
                    elif hold_height is None:
                        hold_height = position[1]
                    # Stock can report a delta of -0.0784 while stationary on the ladder.
                    elif hold_height - position[1] > 0.05 and vertical_delta < -0.10:
                        invalidated = True
                    return

                # Every own position constrains the descent, including reports without a contact bit.
                on_ladder, at_landing = in_rung(position), at_bottom(position)
                if not (on_ladder or at_landing) or (on_ground is True and not at_landing):
                    invalidated = True
                    return
                if on_ground is False or not at_landing:
                    grounded = False
                if tick is None:
                    return
                if on_ground:
                    grounded = (first_lowering is not None and first_lowering - last_lowering >= 0.45
                                and (at_base(position) or (step_tick is not None and tick >= step_tick)))
                elif on_ladder:
                    height = position[1]
                    lowering_step = ((height - last_lowering) / (tick - last_lowering_tick)
                                     if last_lowering_tick is not None and vertical_delta < 0 and height < last_lowering
                                     else 0.0)
                    last_lowering, last_lowering_tick = height, tick
                    if first_lowering is None:
                        first_lowering = last_lowering

            # Each additional rung takes about five ticks plus time for a correction.
            lower_frames = 41 + 6 * (sy - ly - 4)
            minimum_ticks = (
                _LADDER_DESCENT_PHASE_FRAMES["approach"] + _LADDER_DESCENT_HOLD_FRAMES
                + lower_frames + 12 + _LADDER_SETTLE_FRAMES
            )
            if (remaining < minimum_ticks
                    or (deadline is not None and loop.time() + minimum_ticks * 0.05 > deadline)):
                return outcome("budget")
            use_ground_velocity = True
            self._observe_travel_position = observe
            try:
                while True:
                    result = interrupted()
                    if result is not None:
                        return result
                    clear_edge = graph.ladder_edge(source, landing)
                    if phase == "align" and clear_edge is True and remaining > 0 and recoverable_sprint():
                        corridor = graph.ladder_deck(source, ladder.dx, ladder.dz)
                        if not corridor:
                            return abandon("unknown", "edge_unavailable")
                        try:
                            # The previous walking input can clear the stock boost before this neutral is processed.
                            await release_sprint(corridor, {}, last_walk_tick=self._tick - 1)
                        except _StraightWalkUnsafe:
                            return abandon("unknown", "edge_unavailable")
                        continue
                    status = stance_failure(clear_edge, self._standard_ground_motion(blocks, owns_sneak=owns_sneak))
                    if status is not None:
                        return abandon(status, "edge_unavailable")
                    if invalidated:
                        return abandon("unreachable", "position_changed")
                    if phase != "align" and self._teleport_pending is not None:
                        return abandon("unknown", "position_changed")

                    predicted = self._input_position
                    x, y, z = predicted
                    lateral, forward = ladder.offsets(x, z)
                    resting = max(abs(self._velocity[0]), abs(self._velocity[2])) < _REST_SPEED
                    directions = (0.0, 0.0)
                    if phase == "align":
                        if (not self._at_standing_height(sy) or self._observed_ground is False
                                or abs(lateral) > 0.20 or not 1.30 <= forward <= 2.20):
                            return abandon("unknown", "position_changed")
                        if self._teleport_pending is None and not self._jump_was_pressed:
                            if resting and abs(lateral) <= 0.02 and 1.70 <= forward <= 1.92:
                                stage("approach")
                            else:
                                directions = self._ground_target_directions(align_x - x, align_z - z, yaw)
                                if directions is None:
                                    return abandon("unknown", "edge_unavailable")
                    if phase == "approach":
                        if abs(lateral) > 0.18 or y < bottom_eye or forward < 0.20:
                            return abandon("unreachable", "position_changed")
                        if forward <= 0.33:
                            # Brake on submitted position. The first airborne correction
                            # can arrive after the first neutral sneak frame.
                            hold_tick = self._tick
                            stage("hold")
                        else:
                            directions = (0.0, -0.15)
                    if phase == "hold" and frames >= _LADDER_DESCENT_HOLD_FRAMES and hold_height is not None:
                        if not in_rung(self.position) or self._observed_ground is not False:
                            return abandon("unknown", "edge_unavailable")
                        lower_tick = self._tick
                        stage("lower")
                    if phase == "lower" and grounded:
                        if not self._observed_ground or not at_bottom(self.position) or not at_bottom(predicted):
                            return abandon("unknown", "edge_unavailable")
                        self._observe_travel_position = None
                        stage("exit")
                    if phase == "lower" and floor_sample is not None:
                        if not floor_sample_is_current():
                            return abandon("unknown", "position_changed")
                        if step_submitted and stepped_onto_apron(predicted):
                            accepted_level = ly
                            return None
                    if phase in ("exit", "settle"):
                        if (self._observed_ground is not True or not self._at_standing_height(ly)
                                or abs(lateral) > 0.18 or not exit_edge + 0.30 <= forward <= 0.65):
                            return abandon("unreachable", "position_changed")
                        if phase == "exit":
                            if forward <= exit_edge + 0.80:
                                stage("settle")
                            else:
                                directions = (0.0, -0.65)
                        if phase == "settle" and frames >= _LADDER_SETTLE_FRAMES and resting:
                            accepted_level = ly
                            release_input = False
                            return None

                    if remaining <= 0:
                        return outcome("budget")
                    frame_limit = lower_frames if phase == "lower" else _LADDER_DESCENT_PHASE_FRAMES[phase]
                    if frames >= frame_limit:
                        return abandon("unknown", "edge_unavailable")
                    sneak_changed = frames == 0 and phase in ("hold", "lower")
                    if sneak_changed:
                        self._sneaking = phase == "hold"
                        owns_sneak = True
                    self._set_facing(0.0, heading)
                    step_off = (phase == "lower" and floor_sample is not None and (step_tick is not None or (
                        lowering_step < 0 and first_lowering - last_lowering >= 0.45
                        and self._observed_ground is False and in_rung(self.position)
                        and abs(y - bottom_eye) <= .001 and on_step_cells(predicted)
                    )))
                    if step_off:
                        directions = (0.0, -0.65)
                    moving = max(map(abs, directions)) > 0.01
                    release_input |= moving
                    walk_height = validate = None
                    floor_candidate = None
                    if step_off:
                        validate = partial(check_step_off, driving=True)
                    elif (phase == "lower" and self._observed_ground is False and lowering_step < 0
                            and bottom_eye < y < bottom_eye + 1 and in_rung(predicted)):
                        # Keep the observed descent moving through the last rung without projecting an exit.
                        next_height = max(bottom_eye, y + lowering_step)
                        walk_height = lambda x, z: next_height
                        descent = self._server_grounding
                        if (next_height == bottom_eye and descent is not None and descent[0] == last_lowering_tick
                                and self.position is descent[2]
                                and self._position_sequence != self._external_motion_position_sequence):
                            floor_candidate = (descent, self._pose_generation, self._prediction_pose_revision,
                                               observed_floors(step_cells))

                        def validate(_origin, proposal):
                            if not (in_rung(proposal) or at_base(proposal)):
                                raise _StraightWalkUnsafe

                    try:
                        await send_input(
                            False, move_vector=directions, sneak_changed=sneak_changed, walk_height=walk_height,
                            validate_step=validate,
                            landing_target=(ly, rung_columns) if phase == "approach" and frames == 0 else None,
                        )
                        if step_off:
                            step_submitted = True
                        elif floor_candidate is not None and abs(self._input_position[1] - bottom_eye) <= .001:
                            floor_sample = floor_candidate
                    except _StraightWalkUnsafe:
                        if not step_off:
                            return abandon("unknown", "position_changed")
                        try:
                            # The next drive frame or its coast would leave the checked apron.
                            await send_input(False, move_vector=(0.0, 0.0), validate_step=check_step_off)
                        except _StraightWalkUnsafe:
                            return abandon("unknown", "position_changed")
                        moving = False
                    if sneak_changed and phase == "lower":
                        owns_sneak = False
                    remaining -= 1
                    submitted += int(moving)
                    frames += 1
                    await asyncio.sleep(0.05)
            finally:
                self._observe_travel_position = None
                if owns_sneak:
                    self._sneaking = False
                    release_sneak = True

        async def cross_ladder_platform(source, landing):
            nonlocal remaining, submitted, release_input, accepted_level, use_ground_velocity, ladder_deck
            platform = _ladder_platform_geometry(source, landing)
            ladder = platform.ladder
            rx, top, rz = platform.hatch
            low = platform.lower[1]
            ascending = source == platform.lower
            entry_cells = (source, (rx, source[1], rz))
            rise_yaw = math.degrees(math.atan2(-ladder.dx, ladder.dz))
            side_yaw = platform.exit_yaw
            phase = "climb" if ascending else "entry"
            frames = 38 + 6 * (top - low) + 32
            if remaining < frames or deadline is not None and loop.time() + frames * .05 > deadline:
                return outcome("budget")
            if (self._observed_ground is False or not self._at_standing_height(source[1], tolerance=.001)
                    or not at_center(source, *self._input_position[::2])
                    or self._position_sequence == self._external_motion_position_sequence):
                return abandon("unknown", "position_changed")
            flags = self.packets.protocol.binding.ActorFlags
            generation = self._pose_generation
            pose_revision = self._prediction_pose_revision
            terrain_revision = blocks._navigation_revision
            source_position = self.position
            first_tick = self._tick
            observed = rising = None
            downward_rate = 0.
            falling = 0.
            stable = 0
            platform_neutral = 0
            motion = None
            launched = completed = False

            def in_shaft(feet):
                return abs(feet[0] - rx - .5) <= .20 and abs(feet[2] - rz - .5) <= .20

            def entry_sweep(x, z, dx=0., dz=0.):
                return all(cell in entry_cells and graph.in_bounds(cell)
                           for cell in _walking_sweep(source[1], x, z, dx, dz))

            def supports(terrain, feet, level):
                body = terrain.body(feet)
                boxes = terrain.boxes(body)
                x0, y0, z0, x1, y1, z1 = body
                inset = (x0 + .00003, y0, z0 + .00003, x1 - .00003, y1, z1 - .00003)
                return boxes is not None and _feet_support(inset, boxes, .00003) == level

            def exit_directions(feet, yaw):
                return self._ground_target_directions(landing[0] + .5 - feet[0], landing[2] + .5 - feet[2],
                                                      math.radians(yaw))

            try:
                for _ in range(frames):
                    result = interrupted()
                    if result is not None:
                        return result
                    if (self._pose_generation != generation or self._prediction_pose_revision != pose_revision
                            or not self._standard_ground_motion(blocks)
                            or self._actor_flag(flags.SNEAKING) or self._actor_flag(flags.USINGITEM)
                            or self._teleport_pending is not None and self._tick != first_tick):
                        return abandon("unknown", "position_changed")
                    terrain_changed = terrain_revision != blocks._navigation_revision
                    if terrain_changed:
                        if graph.ladder_platform_edge(source, landing) is not True:
                            return abandon("unknown", "edge_unavailable")
                        terrain_revision = blocks._navigation_revision

                    x, eye, z = self._input_position
                    feet = (x, eye - 1.62, z)
                    terrain = _capture_terrain(blocks, feet, ladder=True)
                    if (feet := _collision_pose(terrain, feet)) is None:
                        return abandon("unknown", "edge_unavailable")
                    x, y, z = feet
                    if phase == "climb":
                        lateral, forward = ladder.offsets(x, z)
                        if (abs(lateral) > .20 or not .5 - _LADDER_APPROACH - .20 <= forward <= .65
                                or not low - .001 <= y <= top + .40
                                or y > low + .05 and not in_shaft(feet)):
                            return abandon("unknown", "position_changed")
                    if terrain_changed and motion is not None:
                        motion = replace(motion, _terrain=terrain)
                    new_report = self.position is not source_position
                    if new_report:
                        report = self._server_grounding
                        if report is None or report[2] is not self.position or report[0] < first_tick:
                            return abandon("unknown", "position_changed")
                        source_position = self.position
                        if phase in ("climb", "crest") and in_shaft(feet):
                            if (rising is not None and observed is not None
                                    and y < min(top, observed[2][1] - 1.62) - .05):
                                return abandon("unknown", "position_changed")
                            if not report[1] and low + .02 < y < top and report[3][1] > .10:
                                if rising is None:
                                    rising = y
                            if rising is not None and top - .001 <= y <= top + .40:
                                phase, falling = "crest", report[3][1]
                                stable = 0
                            elif phase == "crest":
                                return abandon("unknown", "position_changed")
                        elif phase in ("entry", "lower") and y < source[1] - .05:
                            if not in_shaft(feet) or y < low - .001:
                                return abandon("unknown", "position_changed")
                            if observed is not None and observed[2][1] - report[2][1] > .05:
                                downward_rate = (report[2][1] - observed[2][1]) / (report[0] - observed[0])
                            elif phase == "lower" and observed is not None and y > observed[2][1] - 1.62 + .05:
                                return abandon("unknown", "position_changed")
                            phase = "lower"
                            stable = 0
                        elif phase in ("jump", "exit"):
                            if motion is None or math.dist(feet, motion.feet_position) > .30:
                                return abandon("unknown", "position_changed")
                            if report[1] and (abs(y - landing[1]) > .05 or not supports(terrain, feet, landing[1])):
                                return abandon("unknown", "position_changed")
                        elif phase in ("crest", "lower"):
                            return abandon("unknown", "position_changed")
                        observed = report
                    if phase == "entry" and (abs(y - source[1]) > .05 or not entry_sweep(x, z)):
                        return abandon("unknown", "position_changed")

                    # The top of the ladder has only a narrow overlap with the feet.
                    # Release and finish the real crest's fall before using it as a launch.
                    if phase in ("crest", "lower"):
                        level = top if phase == "crest" else low
                        vx, _, vz = observed[3]
                        coast_x, coast_z = (v / (1 - _AIR_FRICTION) for v in (vx, vz))
                        final = (abs(y - level) <= .00003 and in_shaft(feet)
                                 and all(supports(terrain, (a, y, b), level)
                                         for a in (x, x + coast_x) for b in (z, z + coast_z)))
                        stable = stable + 1 if final and horizontal_speed() < _REST_SPEED else 0
                        if stable >= 3 and observed is self._server_grounding and observed[2] is self.position:
                            if phase == "crest":
                                phase = "jump"
                            elif observed[1] or downward_rate < 0:
                                phase = "exit"
                            motion = PlayerSimulationState((x, float(level), z), (0., 0., 0.), True,
                                                           side_yaw if ascending else rise_yaw, terrain)

                    directions = (0., 0.)
                    jumping = False
                    if phase in ("jump", "exit"):
                        yaw = side_yaw if ascending else rise_yaw
                        jumping = ascending and not launched
                        if new_report and (launched or phase == "exit"):
                            _, report_floor, _, (vx, vy, vz) = observed
                            contact = landing[1] if report_floor else y
                            motion = PlayerSimulationState((x, contact, z), (vx, 0. if report_floor else vy, vz),
                                                           report_floor, yaw, terrain)
                            if phase == "jump" and not report_floor and _ladder_platform_jump(
                                motion, landing, launch=False,
                            ) is not True:
                                return abandon("unknown", "position_changed")
                        at_landing = (motion.on_ground and abs(y - landing[1]) <= .00003
                                      and horizontal_speed() < _REST_SPEED and at_center(landing, x, z) and not jumping)
                        if at_landing and platform_neutral >= 2:
                            footprint = _walking_footprint(landing[1], x, z)
                            if footprint != {landing} or not dry_cruise_stance(landing):
                                return abandon("unknown", "edge_unavailable")
                            if self._observed_ground is not True:
                                if observed is None or observed is not self._server_grounding or observed[2] is not self.position:
                                    return abandon("unknown", "position_changed")
                                deck = [landing]
                                for cell in islice(route, 1, None):
                                    if (cell[1] != landing[1] or not dry_cruise_stance(cell)
                                            or sum(abs(a - b) for a, b in zip(cell, deck[-1])) != 1):
                                        break
                                    deck.append(cell)
                                floor = blocks.observed_block((landing[0], landing[1] - 1, landing[2]))

                                def still_supported():
                                    return (self._prediction_pose_revision == pose_revision
                                            and blocks.observed_block((landing[0], landing[1] - 1, landing[2])) == floor)

                                ladder_deck = (landing[1], deck, observed, generation, still_supported)
                            accepted_level = landing[1]
                            release_input = False
                            use_ground_velocity = completed = True
                            return None
                        if at_landing:
                            platform_neutral += 1
                        else:
                            platform_neutral = 0
                        if not motion.on_ground or jumping:
                            directions = (0., .65)
                        elif not at_landing:
                            directions = exit_directions(feet, yaw)
                        if directions is None:
                            return abandon("unknown", "edge_unavailable")
                        motion = simulate_player_step(motion, PlayerSimulationControls(*directions, jump=jumping, yaw=yaw))
                        if motion is None or motion.feet_position[1] < (top if ascending else low) - .001:
                            return abandon("unknown", "edge_unavailable")
                        end = motion.feet_position
                        velocity = motion.velocity
                    else:
                        yaw, dy = rise_yaw, 0.
                        if phase == "climb":
                            directions = (0., 1.)
                        elif phase == "entry":
                            yaw = side_yaw + 180.
                            along = (rx + .5 - x) * (rx - source[0]) + (rz + .5 - z) * (rz - source[2])
                            coast = (self._velocity[0] * (rx - source[0]) + self._velocity[2] * (rz - source[2]))
                            if along - coast / (1 - _GROUND_FRICTION) > .07:
                                directions = (0., .4)
                        elif phase == "crest" and y > top:
                            height, falling = _jump_step(y, top, falling)
                            dy = min(top + .40, height) - y
                        elif phase == "lower" and low < y < low + 1 and downward_rate < 0:
                            dy = max(low, y + downward_rate) - y
                        grounded = self._observed_ground is not False
                        accel = _manual_acceleration(self._movement_speed, grounded, False)
                        dx, dz = _horizontal_delta(*directions, math.radians(yaw), accel, 1.)
                        dx += self._velocity[0]
                        dz += self._velocity[2]
                        end = _clip_ladder_step(terrain, feet, (dx, dy, dz))
                        if end is None:
                            return abandon("unknown", "edge_unavailable")
                        if phase == "entry":
                            drag = _GROUND_FRICTION if grounded else _AIR_FRICTION
                            if not entry_sweep(x, z, (end[0] - x) / (1 - drag), (end[2] - z) / (1 - drag)):
                                return abandon("unknown", "position_changed")
                        vx, vz = _horizontal_velocity(dx if abs(end[0] - x - dx) < 1e-8 else 0.,
                                                      dz if abs(end[2] - z - dz) < 1e-8 else 0., grounded)
                        velocity = vx, end[1] - y, vz

                    if remaining <= 0:
                        return outcome("budget")
                    release_input |= jumping or any(directions)
                    self._set_facing(0., yaw)
                    await send_input(False, move_vector=directions, jump_pressed=jumping,
                                     collision_motion=((end[0], end[1] + 1.62, end[2]), velocity))
                    remaining -= 1
                    submitted += int(bool(any(directions)))
                    launched |= jumping
                    await asyncio.sleep(.05)
                return abandon("unknown", "edge_unavailable")
            finally:
                self._finish_jump()
                if not completed:
                    # Cancel or release without a coast from a stale shaft pose.
                    use_ground_velocity = False

        async def cross_water(source, landing):
            nonlocal remaining, submitted, release_input, use_ground_velocity, water_runout, water_footing
            sx, sy, sz = source
            lx, _, lz = landing
            span = abs(lx - sx) + abs(lz - sz)
            dx, dz = (lx - sx) // span, (lz - sz) // span
            heading = math.degrees(math.atan2(-dx, dz))
            eye_y = sy + 1.62
            wire_eye = float(self.packets.protocol.binding.Vec3(y=eye_y).y)
            height_step = math.ldexp(1.0, math.frexp(wire_eye)[1] - 24)
            lip_distance = span - 0.5
            shore = graph._water_shore(source, landing, span)
            if isinstance(shore, _WadingShore):
                return await cross_wading_water(source, landing, shore)
            roofed = isinstance(shore, _RoofedWaterShore)
            if roofed:
                length, backstop, shallow_entry = 1, True, False
            elif isinstance(shore, tuple):
                length, backstop, shallow_entry = shore
            else:
                return abandon(stance_failure(shore), "edge_unavailable")
            active_entry = shallow_entry or backstop
            early_ascent = not backstop and span > _WATER_SHORT_SPAN
            needs_level_input = early_ascent and span == 8
            aim_distance = 3.25 if needs_level_input else 3.0 if early_ascent else 0.35
            entry_face = (0.5 if roofed else 1.5) + _PLAYER_HALF_WIDTH
            minimum_eye = eye_y - (shore.depth if roofed else 3) - .001
            maximum_eye = eye_y + (shore.headroom - 1.8 if roofed else .70)
            runout_end = lip_distance + length - _PLAYER_HALF_WIDTH
            deck = frozenset((lx + dx * n, lz + dz * n) for n in range(length))
            entry_tick = self._tick
            entry_generation = self._pose_generation
            first_tick = last_sent = swim_tick = wall_contact_tick = tilt_tick = rise_tick = rim_tick = None
            confirmed_swim_tick = None
            settle_ground_tick = None
            air_at_entry = 0
            roofed_rise_speed = 0.
            roofed_cutover = None
            cleared_submerged_step = False
            observation = grounded = None
            departed = False
            owns_sprint = owns_sneak = False
            phase, frames = "enter", 0

            def stage(name):
                nonlocal phase, frames
                phase, frames = name, 0

            def progress(position):
                return (position[0] - sx - 0.5) * dx + (position[2] - sz - 0.5) * dz

            def in_lane(position):
                return abs((position[0] - sx - 0.5) * dz - (position[2] - sz - 0.5) * dx) <= 0.20

            def submerged_step_face(position):
                # A small dip can expose a one-block rise under the last wet
                # column. At this depth only the preceding source column is clear.
                if roofed or not backstop or not eye_y - 4.001 <= position[1] < minimum_eye:
                    return None
                column = span - 2
                face = column + .5 - _PLAYER_HALF_WIDTH
                if not column - .5 + _PLAYER_HALF_WIDTH <= progress(position) <= face + .001:
                    return None
                water = (sx + column * dx, sy - 4, sz + column * dz)
                step = (water[0] + dx, water[1], water[2] + dz)
                if blocks._still_water(water) is True and blocks._dry_full_support(step) is True:
                    return face
                return None

            def constrain_step(origin, proposal):
                if not in_lane(origin) or not in_lane(proposal):
                    raise _StraightWalkUnsafe
                start, end = progress(origin), progress(proposal)
                low = -0.20
                high = runout_end
                face = backstop
                if roofed and not minimum_eye <= proposal[1] <= maximum_eye:
                    raise _StraightWalkUnsafe
                if proposal[1] < eye_y - 0.001:
                    low = entry_face
                    high = lip_distance - _PLAYER_HALF_WIDTH
                    face = True
                    if proposal[1] < minimum_eye:
                        face_at_depth = submerged_step_face(origin)
                        if face_at_depth is None:
                            raise _StraightWalkUnsafe
                        high = face_at_depth
                if start < low - 0.001 or start > high + 0.001 or end < low - 0.001:
                    raise _StraightWalkUnsafe
                if end > high:
                    if not face:
                        raise _StraightWalkUnsafe
                    # Keep thrust at the known solid face while reporting the
                    # contact pose and removing velocity into the wall.
                    adjustment = high - 0.0001 - end
                    return proposal[0] + dx * adjustment, proposal[2] + dz * adjustment
                return proposal[0], proposal[2]

            def on_deck(position):
                return (position is not None and in_lane(position)
                        and abs(position[1] - eye_y) <= 0.05
                        and lip_distance + _PLAYER_HALF_WIDTH <= progress(position) <= runout_end + 0.001)

            def observed_water(position):
                x, y, z = position
                minimum_progress = entry_face if roofed else 2.50 if active_entry else 1.60
                return (minimum_progress <= progress(position) <= lip_distance - 0.29
                        and blocks._still_water((math.floor(x), math.floor(y - 1.62), math.floor(z))) is True)

            def exited_swimming():
                return (confirmed_swim_tick is not None and self._swimming is False
                        and self._swim_metadata_tick > confirmed_swim_tick)

            def observe(tick, on_ground, position, dy):
                nonlocal observation, departed, rise_tick, rim_tick, grounded, roofed_rise_speed
                if first_tick is None or (tick is not None and tick < first_tick):
                    return
                along, y = progress(position), position[1]
                if (not in_lane(position) or not -0.20 <= along <= runout_end + 0.001
                        or y > maximum_eye or (y < minimum_eye and submerged_step_face(position) is None)
                        or (along > lip_distance - _PLAYER_HALF_WIDTH + 0.03 and y < eye_y - 0.05)):
                    departed = True
                    return
                if rim_tick is not None and y < eye_y - 0.05:
                    departed = True
                    return
                if grounded is not None and (on_ground is False or not on_deck(position)
                                              or math.dist(grounded[1], position) > 0.035):
                    grounded = None
                if tick is None:
                    return
                observation = (tick, on_ground, position)
                if tilt_tick is not None and tick >= tilt_tick and not on_ground:
                    if roofed:
                        roofed_rise_speed = dy if 0. < dy <= .300001 else 0.
                    if (dy > 0.05 and y < eye_y - 0.05
                            and (observed_water(position) if early_ascent
                                 else lip_distance - 0.36 <= along < lip_distance)):
                        rise_tick = tick
                    if (rise_tick is not None and tick > rise_tick and y >= eye_y - 0.05
                             and lip_distance - 0.32 <= along <= lip_distance + 1.5):
                        rim_tick = tick if rim_tick is None else rim_tick
                if ((roofed or cleared_submerged_step) and rise_tick is not None and tick > rise_tick
                        and on_ground and on_deck(position)):
                    rim_tick = tick if rim_tick is None else rim_tick
                if rim_tick is not None and tick >= rim_tick and on_ground and on_deck(position) and grounded is None:
                    grounded = (tick, position)

            def roofed_rise_height(x, z):
                y = self._input_position[1]
                if (phase == "rise" and rise_tick is not None
                        and self._tick <= rise_tick + 6 and y < eye_y):
                    # Carry the measured climb towards the lip between sparse
                    # corrections. The roof leaves room for the standing pose.
                    return min(eye_y, y + roofed_rise_speed)
                return y

            self._observe_travel_position = observe
            try:
                while True:
                    result = interrupted()
                    if result is not None:
                        return result
                    if (self._pose_generation != entry_generation
                            or self._position_sequence == self._external_motion_position_sequence
                            or self._teleport_pending is not None and self._tick > entry_tick):
                        return abandon("unknown", "position_changed")
                    if departed:
                        return abandon("unknown", "position_changed")
                    air = self._navigation_air_supply()
                    current_shore = graph._water_shore(source, landing, span)
                    clear = (current_shore == shore if isinstance(current_shore, (tuple, _RoofedWaterShore))
                             else current_shore)
                    status = stance_failure(clear, self._standard_motion(blocks, owns_sprint=owns_sprint,
                                                                          owns_sneak=owns_sneak))
                    if status is not None:
                        return abandon(status, "edge_unavailable")
                    if air is None or air < 80:
                        return abandon("unknown", "edge_unavailable")
                    if first_tick is None:
                        if not water_entry_fits(shore):
                            return outcome("budget")
                        observed = self.position
                        x, y, z = self._input_position
                        at_source = observed is not None and (
                            at_center(source, observed[0], observed[2])
                            or verified_flat_approach(source, observed, carried=water_window_approach)
                        )
                        if (not self._standard_ground_motion(blocks) or not self._water_ready()
                                or not self._at_standing_height(sy) or self._observed_ground is False
                                or not at_source or not at_center(source, x, z)
                                or max(abs(self._velocity[0]), abs(self._velocity[2])) >= _REST_SPEED
                                or y != observed[1]
                                or (self._ground_correction_tick is None and abs(y - wire_eye) > height_step)):
                            return abandon("unknown", "edge_unavailable")
                        if self._teleport_pending is not None or self._jump_was_pressed:
                            await send_input(False, move_vector=(0.0, 0.0))
                            remaining -= 1
                            await asyncio.sleep(0.05)
                            continue
                        first_tick = self._tick
                        use_ground_velocity = True

                    current = observation
                    if current is not None and (last_sent is None or current[0] > last_sent or current[2] != self.position):
                        current = None
                    if (phase == "enter" and current is not None and not current[1] and observed_water(current[2])):
                        air_at_entry = air
                        stage("submerge")
                    if phase == "submerge" and active_entry and owns_sneak and air < air_at_entry:
                        stage("stand")
                    if (phase == "submerge" and not active_entry and current is not None and not current[1]
                            and air < air_at_entry and current[2][1] < sy - 0.03 and observed_water(current[2])
                            and max(abs(self._velocity[0]), abs(self._velocity[2])) <= 0.035):
                        stage("prime")
                    if (phase == "start" and swim_tick is not None and self._swimming is True
                            and self._swim_metadata_tick >= swim_tick):
                        confirmed_swim_tick = self._swim_metadata_tick
                        stage("wall")
                    # Longer crossings start rising from a correction after swim input
                    # and confirmed by the current pose. A six-column crossing first
                    # commits a level input from that correction.
                    if (phase == "step_lift" and current is not None and not current[1]
                            and current[2] is self.position and current[2][1] >= minimum_eye):
                        # Clear the submerged step before entering the ordinary
                        # wall approach. Holding the same rise through both
                        # contacts otherwise changes the dry bank takeoff.
                        cleared_submerged_step = True
                        stage("wall")
                        wall_contact_tick = None
                    if phase == "wall" and self._swimming is True and current is not None and not current[1]:
                        step_face = submerged_step_face(current[2])
                        touching_step = (step_face is not None and abs(progress(current[2]) - step_face) <= .001
                                         and current[2] is self.position)
                        close = (progress(self._input_position) >= lip_distance - .80 if roofed else
                                 progress(current[2]) >= lip_distance - aim_distance
                                 or (wall_contact_tick is not None and self._swim_metadata_tick >= wall_contact_tick))
                        if touching_step:
                            stage("step_lift")
                        elif (observed_water(current[2]) and close
                                and (not early_ascent or (current[0] > swim_tick and current[0] >= confirmed_swim_tick
                                                          and current[2] is self.position
                                                          and self._observed_ground is False))
                                and (not needs_level_input or (self._tick >= current[0] + 2
                                                               and self._input_position is not current[2]))):
                            stage("rise")
                            tilt_tick = self._tick
                    # Once clear of the lip, an open bank allows a coast.
                    # A short bank holds forward against the step until ground is observed.
                    coast_start = lip_distance + (0.30 if length <= 3 else 0.55)
                    along = progress(self._input_position)
                    vx, _, vz = self._velocity
                    air_thrust = _manual_acceleration(self._movement_speed, grounded=False, sprinting=True)
                    one_more_coast = along + (vx * dx + vz * dz + air_thrust) / (1 - _AIR_FRICTION)
                    if (roofed and phase == "rise" and roofed_cutover is None and rise_tick is not None
                            and roofed_rise_speed > 0. and self._tick <= rise_tick + 7
                            and observation is not None and observation[2] is self.position
                            and along > lip_distance - _PLAYER_HALF_WIDTH
                            and abs(self._input_position[1] - eye_y) <= .001):
                        # A submitted frame carried the measured rise over the
                        # support. The single backed bank contains the rest of the sweep.
                        roofed_cutover = self._position_sequence
                    modeled_deck = (roofed_cutover is not None and self._position_sequence == roofed_cutover
                                    and self._pose_generation == entry_generation and exited_swimming()
                                    and on_deck(self._input_position))
                    if phase == "rise" and modeled_deck:
                        stage("brake")
                        self._sprint_key = False
                    if (phase == "rise" and rim_tick is not None and rim_tick <= last_sent
                            and (grounded is not None
                                 or (not backstop and (along >= coast_start or one_more_coast > runout_end)))):
                        stage("brake")
                        self._sprint_key = False
                    actual_deck = (grounded is not None and grounded[0] <= last_sent
                                   and self._observed_ground is True and exited_swimming() and on_deck(self.position))
                    if phase == "brake" and (actual_deck or modeled_deck):
                        settle_ground_tick = grounded[0] if actual_deck else None
                        stage("settle")
                    if phase == "settle":
                        if not (actual_deck or modeled_deck):
                            return abandon("unknown", "edge_unavailable")
                        if actual_deck and grounded[0] != settle_ground_tick:
                            settle_ground_tick = grounded[0]
                            frames = 0
                        if (frames >= 6 and math.isclose(self._movement_speed, 0.1, rel_tol=0, abs_tol=1e-6)
                                and max(abs(self._velocity[0]), abs(self._velocity[2])) < _REST_SPEED):
                            correction = self._server_grounding
                            cells = frozenset((x, sy, z) for x, z in deck)
                            if actual_deck and correction is not None and correction[1] and correction[2] is self.position:
                                water_runout = (self._pose_generation, self.position, cells)
                            elif modeled_deck:
                                water_footing = entry_generation, roofed_cutover, cells
                            self._pending_landing = None
                            self._set_facing(0.0, heading)
                            release_input = False
                            return None

                    if remaining <= 2:
                        return outcome("budget")
                    if frames >= _WATER_PHASE_TICKS[phase]:
                        return abandon("unknown", "edge_unavailable")
                    if roofed and phase in ("enter", "submerge", "stand"):
                        forward = .70 if phase == "enter" else .38
                    elif phase == "enter":
                        forward = 1.0 if active_entry else 0.45
                    else:
                        forward = float(phase in ("start", "wall", "step_lift", "rise")
                                        or (active_entry and phase in ("submerge", "stand", "prime")))
                    self._set_facing(-60.0 if phase in ("step_lift", "rise", "brake", "settle") else 0.0, heading)
                    sneak_changed = active_entry and frames == 0 and phase in ("submerge", "stand")
                    if sneak_changed:
                        self._sneaking = phase == "submerge"
                        owns_sneak = True
                    if phase == "prime":
                        self._sprint_key = owns_sprint = True
                    # The writer can accept a directional frame before its
                    # await returns. Own the release through that interval.
                    release_input = True
                    if phase == "start" and swim_tick is None:
                        self._water_swim_tick = self._tick
                        swim_tick = last_sent = await self._submit_swim(True, (0.0, forward),
                                                                       constrain_horizontal=constrain_step,
                                                                       before_send=check_follow_target,
                                                                       before_direction_submit=target_check)
                    else:
                        last_sent = await send_input(False, move_vector=(0.0, forward), sneak_changed=sneak_changed,
                                                     constrain_horizontal=constrain_step,
                                                     walk_height=roofed_rise_height if roofed else None,
                                                     landing_target=(sy, deck) if last_sent is None else None)
                    remaining -= 1
                    submitted += int(forward > 0)
                    frames += 1
                    if (backstop and phase == "wall" and wall_contact_tick is None
                            and self._input_position[1] < eye_y - 0.001
                            and progress(self._input_position) >= lip_distance - _PLAYER_HALF_WIDTH - 0.001):
                        # A correct contact prediction can suppress redundant position
                        # corrections. Wait for swim metadata covering this frame.
                        wall_contact_tick = last_sent
                    if phase == "stand":
                        owns_sneak = False
                        stage("prime")
                    elif phase == "prime":
                        stage("start")
                        if not active_entry:
                            continue
                    await asyncio.sleep(0.05)
            except _StraightWalkUnsafe:
                return abandon("unknown", "position_changed")
            finally:
                self._observe_travel_position = None
                self._water_swim_tick = None
                if release_input:
                    # A neutral abort is safe at the current pose. Its
                    # remaining drift has not necessarily passed the sweep.
                    use_ground_velocity = False
                if owns_sneak:
                    self._sneaking = False
                    if self._pose_generation == entry_generation:
                        self._sneak_release_pending = True
                if owns_sprint:
                    self._sprint_key = False
                    # The deadline may end before a neutral frame can be submitted.
                    self._sprint_release_pending = self._sprinting

        def tread_run(source, route, *, traversal=False):
            landing = route[0]
            dx, dz = landing[0] - source[0], landing[2] - source[2]
            run = [landing]
            if not (abs(dx) + abs(dz) == 1 or is_stair_ascent(source, landing)):
                return run, ()
            direction = (dx > 0) - (dx < 0), (dz > 0) - (dz < 0)
            descends = landing[1] < source[1]
            last_tread = len(run)
            pending_platform = []
            platforms = []
            for following in islice(route, 1, None):
                if (following[0] - landing[0], following[2] - landing[2]) != direction:
                    break
                if graph.edge(landing, following) is not True:
                    break
                continues = traversal_leg(landing, following) if traversal else graph.uses_tread(landing, following)
                if continues:
                    if following[1] < landing[1]:
                        if platforms or pending_platform:
                            break
                        descends = True
                    platforms.extend(pending_platform)
                    pending_platform.clear()
                    last_tread = len(run) + 1
                elif (not descends and following[1] == landing[1]
                      and dry_cruise_stance(landing) and dry_cruise_stance(following)):
                    if not pending_platform:
                        pending_platform.append(landing)
                    pending_platform.append(following)
                else:
                    break
                run.append(following)
                landing = following
            del run[last_tread:]
            if len(run) > 1:
                x, _, z = self._input_position
                height = tread_contact(traversal=traversal)
                if height is False or height is None:
                    return run[:1], ()
                origin = (x, height, z)
                if traversal:
                    direct = graph.traversal_edge(source, run[-1], feet=origin)
                else:
                    direct = tread_direct(blocks, origin, run[-1], axis_orders=bool(platforms))
                if direct is not True:
                    return run[:1], ()
            return run, tuple(platforms)

        async def cross_tread(source, run, *, platforms=(), arrival_goal=None, fall_goal=None, runout=(),
                              offset_entry=False, traversal=False):
            nonlocal accepted_level, remaining, submitted, release_input, release_walk_height, use_ground_velocity
            nonlocal tread_walk_height, tread_contact_sweep, tread_uses_traversal
            surface_stance = traversal_stance if traversal else tread_stance
            surface_footing = traversal_footing if traversal else tread_footing
            surface_sweep = traversal_sweep if traversal else tread_sweep
            landing = run[-1]
            columns = frozenset(cell[::2] for cell in (source, *run))
            tx, tz = landing[0] + .5, landing[2] + .5
            generation = self._pose_generation
            pose = self._ordinary_prediction_pose()
            x, initial_y, z = self._input_position
            contact = self._idle_contact_at(blocks)
            if contact is not None:
                dx, dz = run[0][0] - source[0], run[0][2] - source[2]
                preceding = source
                height = initial_y - 1.62
                if (abs(dx) + abs(dz) != 1 or platforms or self._foot_cell(contact.position) != source
                        or not at_center(source, x, z) or max(map(abs, self._velocity)) >= _REST_SPEED):
                    return abandon("unknown", "landing_unconfirmed")
                for cell in run:
                    floor = surface_stance(blocks, cell)
                    if (floor is None or floor is False or floor > height + _POSE_TOLERANCE
                            or (cell[0] - preceding[0], cell[2] - preceding[2]) != (dx, dz)
                            or graph.is_door(cell) or any(plate == cell for plate, _ in rules.pressure_passages)):
                        return abandon("unknown", "landing_unconfirmed")
                    height, preceding = floor, cell
            drop_tick = None
            fall_report = fall_position = fall_contact = None
            fall_terrain = None
            committed_contact = False
            fall_speed = 0.
            dry_runout = ()
            last_refinement = None
            yaw = math.atan2(x - tx, tz - z)
            self._set_facing(0., math.degrees(yaw))

            class UnsafeTread(_StraightWalkUnsafe):
                pass

            def sweep_height(origin, next_x, next_z, *, end_height=None, contact_walk=False):
                x, eye_y, z = origin
                if self._pose_generation != generation or self._teleport_pending is not None:
                    raise UnsafeTread("unknown")
                if not all(map(dry_cruise_stance, platforms)):
                    raise UnsafeTread("unknown")
                footing = (surface_footing(blocks, (x, eye_y - 1.62, z)) if contact_walk
                           else tread_contact(traversal=traversal))
                if footing is False or footing is None:
                    raise UnsafeTread("unknown")
                level = surface_sweep(blocks, (x, footing, z), (next_x, next_z), end_height=end_height,
                                      axis_orders=(traversal or offset_entry or contact_walk or bool(platforms)
                                                   or self._observed_ground is None))
                if level is False or level is None:
                    raise UnsafeTread("unknown" if level is None else "unreachable")
                if contact_walk and level > footing + _POSE_TOLERANCE:
                    raise UnsafeTread("unknown")
                return level + 1.62

            def walk_height(next_x, next_z, *, end_height=None):
                return sweep_height(self._input_position, next_x, next_z, end_height=end_height,
                                    contact_walk=self._idle_contact_at(blocks) is not None)

            def check_coast(origin, proposal):
                end = tuple(origin[axis] + (proposal[axis] - origin[axis]) / (1 - _GROUND_FRICTION)
                            for axis in (0, 2))
                walk_height(*end)

            def check_tread_contact_coast(origin, proposal):
                height = sweep_height(origin, proposal[0], proposal[2], contact_walk=True)
                if abs(height - proposal[1]) > _POSE_TOLERANCE:
                    raise UnsafeTread("unknown")
                end = tuple(origin[axis] + (proposal[axis] - origin[axis]) / (1 - _GROUND_FRICTION)
                            for axis in (0, 2))
                sweep_height(origin, *end, contact_walk=True)
                if rules.pressure_passages:
                    check_pressure_step(origin, proposal, acquire=False)

            use_ground_velocity = True
            tread_walk_height = walk_height
            tread_contact_sweep = check_tread_contact_coast if contact is not None else None
            tread_uses_traversal = traversal
            while True:
                if (stop := interrupted()) is not None:
                    return stop
                x, eye_y, z = self._input_position
                end = surface_stance(blocks, landing)
                if end is None or end is False:
                    return "edge_unavailable"
                # The contact frame still carries the displacement onto the tread.
                settled_at_end = (math.hypot(x - tx, z - tz) < .05 and abs(eye_y - end - 1.62) < .005
                                  and horizontal_speed() < _REST_SPEED and self._velocity[1] == 0.)
                if self._teleport_pending is not None and self._observed_ground is True:
                    if remaining <= 0:
                        return outcome("budget")
                    await send_input(False)
                    remaining -= 1
                    await asyncio.sleep(.05)
                    continue
                if self._observed_ground is False and self._idle_contact_at(blocks) is None:
                    correction = self._server_grounding
                    if (traversal or drop_tick is None or correction is None or correction[0] < drop_tick or correction[1]
                            or correction[2] is not self.position or self._pose_generation != generation
                            or pose is None or self._ordinary_prediction_pose() != pose
                            or self._teleport_pending is not None or self._jump_floor_y is not None
                            or self._pending_landing is not None or not self._standard_ground_motion(blocks)
                            or not all(map(math.isfinite, self._input_position))
                            or (math.floor(x), math.floor(z)) not in columns):
                        return abandon("unknown", "position_changed")
                    if not all(map(dry_cruise_stance, platforms)):
                        return abandon("unknown", "edge_unavailable")
                    if correction is not fall_report:
                        _, _, position, velocity = correction
                        if position is not self._input_position or not all(map(math.isfinite, velocity)) or velocity[1] > 0:
                            return abandon("unknown", "position_changed")
                        fall_report, fall_position = correction, position
                        fall_speed, fall_contact = velocity[1], None
                        fall_terrain = blocks._new_navigation_terrain_reads()
                        committed_contact = False
                    elif self._input_position is not fall_position:
                        return abandon("unknown", "position_changed")

                    def safe_fall_floors(next_x, next_z):
                        floors = tread_fall_floors(blocks, (x, eye_y - 1.62, z), (next_x, next_z),
                                                   falling_to=min(initial_y - 1.62, end))
                        if floors is None or floors is False:
                            raise UnsafeTread("unknown")
                        return floors

                    def fall_height(next_x, next_z):
                        nonlocal fall_speed, fall_contact
                        if (math.floor(next_x), math.floor(next_z)) not in columns:
                            raise UnsafeTread("unknown")
                        _, floor = safe_fall_floors(next_x, next_z)
                        next_y, fall_speed = _jump_step(eye_y, floor + 1.62, fall_speed)
                        fall_contact = floor if next_y == floor + 1.62 else None
                        if fall_contact is not None:
                            _, fall_speed = _jump_step(next_y, next_y, 0.)
                        return next_y

                    grounded = (fall_contact is not None
                                and tread_footing(blocks, (x, eye_y - 1.62, z)) == fall_contact)
                    if grounded and fall_goal is not None and not release_input and settled_at_end:
                        if not runout and graph.check_goal(fall_goal, landing, eye=self._input_position)[0] is True:
                            if (dry_runout and committed_contact and blocks._navigation_terrain_current(fall_terrain)
                                    and self._velocity == (0., 0., 0.)):
                                self._remember_idle_contact(blocks, fall_position, pose)
                            return outcome("reached", landing)
                        if runout:
                            corridor = (landing, *runout)
                            if (all(dry_surface_level(cell) in (-1, 0) for cell in corridor)
                                    and all(graph.edge(a, b) is True for a, b in pairwise(corridor))):
                                dry_runout = corridor
                                run.extend(runout)
                                columns |= frozenset(cell[::2] for cell in runout)
                                landing, runout = run[-1], ()
                                tx, tz = landing[0] + .5, landing[2] + .5
                                yaw = math.atan2(x - tx, tz - z)
                                self._set_facing(0., math.degrees(yaw))
                    if remaining <= 0:
                        return outcome("budget")
                    directions = (0., 0.)
                    if grounded and math.hypot(tx - x, tz - z) >= .05:
                        if not dry_runout and tread_direct(blocks, (x, fall_contact, z), landing) is not True:
                            return abandon("unknown", "edge_unavailable")
                        directions = self._ground_target_directions(tx - x, tz - z, yaw)
                        if directions is None:
                            return abandon("unknown", "position_changed")
                    moving = max(map(abs, directions)) > .01
                    tick = self._tick

                    def check_fall_coast(origin, proposal):
                        dx, dz = proposal[0] - x, proposal[2] - z
                        drag_loss = 1 - _GROUND_FRICTION
                        low, _ = safe_fall_floors(x + dx / drag_loss, z + dz / drag_loss)
                        if low < fall_contact:
                            coast = 1 + _GROUND_FRICTION / (1 - _AIR_FRICTION)
                            safe_fall_floors(x + dx * coast, z + dz * coast)

                    height = fall_height
                    validate = check_fall_coast if moving else None
                    if dry_runout and grounded:
                        height = partial(mixed_surface_height, dry_runout, predicted_contact=True)
                        validate = partial(check_surface_coast, height)
                    handoff = None
                    proposal_position = None
                    dx, dz = landing[0] - source[0], landing[2] - source[2]
                    forward = ((dx > 0) - (dx < 0), (dz > 0) - (dz < 0))

                    def check_fall_submission(origin, proposal):
                        nonlocal handoff, proposal_position
                        if validate is not None:
                            with blocks._track_navigation_terrain(fall_terrain):
                                validate(origin, proposal)
                        proposal_position = proposal
                        if (not any(directions) and not grounded and fall_contact is None
                                and proposal[1] < origin[1] and end <= initial_y - 1.62
                                and sum(map(abs, forward)) == 1):
                            handoff = proposal

                    def checked_height(next_x, next_z):
                        with blocks._track_navigation_terrain(fall_terrain):
                            return height(next_x, next_z)

                    try:
                        await send_input(False, move_vector=directions, walk_height=checked_height, predict_grounded=grounded,
                                         validate_step=check_fall_submission, tread_fall=True)
                    except _StraightWalkUnsafe:
                        return abandon("unknown", "edge_unavailable")
                    finally:
                        if self._tick != tick:
                            release_input = moving and self._unconfirmed_ground_release_tick != tick
                    if self._server_grounding is fall_report and self.position is fall_report[2]:
                        fall_position = self._input_position
                        if (proposal_position is not fall_position or not blocks._navigation_terrain_current(fall_terrain)
                                or self._ordinary_prediction_pose() != pose):
                            committed_contact = False
                        elif not grounded and fall_contact is not None and not moving and fall_position[1] < eye_y:
                            # Only the successful frame that clips onto the tread establishes contact.
                            committed_contact = True
                        if handoff is fall_position and self._ordinary_prediction_pose() == pose:
                            vx, _, vz = self._velocity
                            self._idle_fall_release = _IdleFallRelease(
                                handoff, (vx, fall_speed, vz), pose, fall_report, end, columns, forward,
                            )
                        if dry_runout and grounded:
                            fall_contact = fall_position[1] - 1.62
                    remaining -= 1
                    submitted += moving
                    await asyncio.sleep(.05)
                    continue
                refining = False
                try:
                    if not math.isclose(walk_height(tx, tz, end_height=end), end + 1.62, abs_tol=.005):
                        raise UnsafeTread("unreachable")
                    if settled_at_end:
                        if release_input:
                            if not await release():
                                return outcome("budget")
                            release_input = False
                            continue
                        if (arrival_goal is None
                                or graph.check_goal(arrival_goal, landing, eye=(x, eye_y, z))[0] is True):
                            accepted_level = landing[1]
                            release_walk_height = None
                            return None
                        settled_xy = _float32(x), _float32(z)
                        if settled_xy == last_refinement:
                            return abandon("unknown", "goal_unmatched")
                        last_refinement = settled_xy
                        refining = True
                    if remaining <= 0:
                        return outcome("budget")
                    directions = self._ground_target_directions(tx - x, tz - z, yaw)
                    if directions is None:
                        raise UnsafeTread("unknown")
                    release_walk_height = walk_height
                    tick = self._tick
                    moving = max(map(abs, directions)) > .01
                    dropped = False

                    def validate(origin, proposal):
                        nonlocal dropped
                        if self._idle_contact_at(blocks) is None:
                            check_coast(origin, proposal)
                        if offset_entry or traversal and rules.pressure_passages:
                            try:
                                check_pressure_step(origin, proposal, acquire=False)
                            except _StraightWalkUnsafe:
                                raise UnsafeTread("unknown") from None
                        dropped = proposal[1] < origin[1] - .005
                        if refining and all(_float32(origin[axis]) == _float32(proposal[axis]) for axis in (0, 2)):
                            raise UnsafeTread("unknown")

                    if traversal:
                        await send_traversal_input(send_input, directions, walk_height=walk_height,
                                                   validate_step=validate, contact_sweep=tread_contact_sweep)
                    else:
                        try:
                            await send_contact_input(send_input, directions, walk_height=walk_height,
                                                     validate_step=validate, supported_height=True,
                                                     contact_sweep=tread_contact_sweep)
                        finally:
                            release_input |= (moving or refining) and self._tick != tick
                    if dropped and drop_tick is None:
                        drop_tick = tick
                except UnsafeTread as error:
                    return abandon("unknown", "goal_unmatched") if refining else abandon(str(error), "edge_unavailable")
                except _StraightWalkUnsafe:
                    return abandon("unknown", "edge_unavailable")
                remaining -= 1
                submitted += moving
                await asyncio.sleep(.05)

        async def cross_wading_water(source, landing, shore):
            nonlocal remaining, submitted, release_input, use_ground_velocity, water_footing
            sx, sy, sz = source
            lx, _, lz = landing
            span = len(shore.depths)
            dx, dz = (lx - sx) // span, (lz - sz) // span
            yaw = math.degrees(math.atan2(-dx, dz))
            lip = span - .5
            eye_y = sy + 1.62
            shelf_start = shore.depths.index(1, shore.shoal)
            deck = frozenset((lx + dx * n, sy, lz + dz * n) for n in range(shore.length))
            finish = lip + shore.length - _PLAYER_HALF_WIDTH
            deep = shore.depths.count(3)
            air = self._navigation_air_supply()
            if not water_entry_fits(shore):
                return outcome("budget")
            x, y, z = self._input_position
            if (not self._standard_ground_motion(blocks) or not at_center(source, x, z)
                    or not self._at_standing_height(sy) or self._observed_ground is False
                    or self._teleport_pending is not None or self._jump_was_pressed
                    or horizontal_speed() >= _REST_SPEED or air is None or air < 80 + 8 * deep):
                return abandon("unknown", "edge_unavailable")
            first_tick = self._tick
            generation = self._pose_generation
            source_air = None
            swim_tick = swim_confirmed = jump_tick = None
            jump_sequence = None
            phase, held_sneak, held_sprint = "wade", False, False
            wet_ticks = settled = waiting_for_shelf = 0

            def along(pos):
                return (pos[0] - sx - .5) * dx + (pos[2] - sz - .5) * dz

            def clear_lane(pos):
                x, y, z = pos
                return (abs((x - sx - .5) * dz - (z - sz - .5) * dx) <= .20
                        and -.20 <= along(pos) <= finish + .001 and eye_y - 3.001 <= y <= eye_y + .70)

            def below_bed(column, y):
                depth = shore.depths[column] if column < span else 0
                return depth < 3 and y < eye_y - depth - .001

            def bed_face(column):
                return column - .5 - _PLAYER_HALF_WIDTH

            def constrain(origin, proposal):
                if not clear_lane(origin) or not clear_lane(proposal):
                    raise _StraightWalkUnsafe
                start, end = along(origin), along(proposal)
                if end < start - .001:
                    raise _StraightWalkUnsafe
                # The known bed tops can clip motion into either a submerged
                # ledge or the last dry rise. Vertical proposal comes first.
                first = max(1, math.floor(start + .5 - _PLAYER_HALF_WIDTH))
                last = min(span, math.floor(end + .5 + _PLAYER_HALF_WIDTH))
                for column in range(first, last + 1):
                    if not below_bed(column, proposal[1]):
                        continue
                    wall = bed_face(column)
                    if start > wall + .001:
                        raise _StraightWalkUnsafe
                    offset = min(0., wall - .0001 - end)
                    return proposal[0] + dx * offset, proposal[2] + dz * offset
                return proposal[0], proposal[2]

            def dry_surface(x, z):
                cells = _walking_footprint(sy, x, z)
                return eye_y if cells & deck else None

            def on_wet_shelf(position):
                return (abs(position[1] - (eye_y - 1)) <= .001
                        and shelf_start - .5 + _PLAYER_HALF_WIDTH <= along(position) <= bed_face(span) + .001)

            def upper_footing(position):
                x, y, z = position
                if abs(y - eye_y) > .001:
                    return False
                vx, _, vz = self._velocity
                return deck.issuperset(_walking_sweep(sy, x, z, vx / (1 - _GROUND_FRICTION),
                                                     vz / (1 - _GROUND_FRICTION)))

            use_ground_velocity = True
            try:
                while True:
                    result = interrupted()
                    if result is not None:
                        return result
                    if (self._pose_generation != generation or self._teleport_pending is not None
                            or self._position_sequence == self._external_motion_position_sequence
                            or not clear_lane(self._input_position)):
                        return abandon("unknown", "position_changed")
                    current = graph._water_shore(source, landing, span)
                    status = stance_failure(current == shore if isinstance(current, _WadingShore) else current,
                                            self._standard_motion(blocks, owns_sprint=held_sprint,
                                                                  owns_sneak=held_sneak))
                    if status is not None:
                        return abandon(status, "edge_unavailable")
                    air = self._navigation_air_supply()
                    if air is None or air < 80:
                        return abandon("unknown", "edge_unavailable")
                    ground = self._server_grounding
                    confirmed = (ground is not None and ground[0] >= first_tick and ground[2] is self.position)
                    if (phase == "wade" and confirmed and not ground[1]
                            and along(ground[2]) >= shore.deep - .5 and ground[2][1] < eye_y - .25):
                        phase, source_air = "submerge", air
                    if phase == "submerge" and held_sneak and air < source_air:
                        phase = "stand"
                    if phase == "swim_start" and swim_tick is not None and (
                            self._swimming is True and self._swim_metadata_tick >= swim_tick):
                        phase, swim_confirmed = "swim", self._swim_metadata_tick
                    # The clipped approach can reach a bed face without a new
                    # position packet. A native swim report is required to
                    # command upward swim; shelf contact is a separate receipt.
                    if (phase == "swim" and self._swimming is True
                            and any(below_bed(column, self._input_position[1])
                                    and abs(along(self._input_position) - bed_face(column)) <= .001
                                    for column in range(shore.shoal, span))):
                        phase = "rise"
                    if (phase in ("rise", "await_shelf") and self._swimming is False
                            and self._swim_metadata_tick > swim_confirmed):
                        if (confirmed and ground[0] >= swim_tick and ground[1] and self._observed_ground is True
                                and on_wet_shelf(ground[2])):
                            self._input_position, self._velocity = ground[2], ground[3]
                            jump_sequence = self._position_sequence
                            self._sprint_key = False
                            phase = "shelf_approach"
                        elif (abs(self._input_position[1] - (eye_y - 1)) <= .05
                              and along(self._input_position) >= bed_face(span) - .001):
                            if waiting_for_shelf >= 12:
                                return abandon("unknown", "edge_unavailable")
                            self._sprint_key = False
                            phase = "await_shelf"
                    if phase in ("shelf_approach", "shelf"):
                        if self._swimming is not False or not on_wet_shelf(self._input_position):
                            return abandon("unknown", "position_changed")
                        if self._position_sequence != jump_sequence:
                            if (not confirmed or not ground[1] or not on_wet_shelf(ground[2])):
                                return abandon("unknown", "position_changed")
                            self._input_position, self._velocity = ground[2], ground[3]
                            jump_sequence, wet_ticks = self._position_sequence, 0
                        if (phase == "shelf_approach"
                                and along(self._input_position) >= bed_face(span) - .10):
                            phase = "shelf"
                    if phase == "shelf":
                        if (wet_ticks >= 6 and horizontal_speed() < _REST_SPEED
                                and math.isclose(self._movement_speed, .1, abs_tol=1e-6)):
                            # The grounded approach does not license a leap
                            # from a different contact that BDS has never confirmed.
                            if (not confirmed or not ground[1]
                                    or along(ground[2]) < bed_face(span) - .10):
                                return abandon("unknown", "edge_unavailable")
                            phase = "jump"
                    if phase == "air" and self._position_sequence != jump_sequence:
                        if (not confirmed or not ground[1] or ground[0] < jump_tick
                                or not upper_footing(self._input_position)):
                            return abandon("unknown", "position_changed")
                        jump_sequence = self._position_sequence
                        phase = "stop"
                    if phase == "air" and self._jump_floor_y is None and upper_footing(self._input_position):
                        phase = "stop"
                    if phase == "stop":
                        if self._position_sequence != jump_sequence or not upper_footing(self._input_position):
                            return abandon("unknown", "position_changed")
                        if settled >= 2 and horizontal_speed() < _REST_SPEED:
                            if not (confirmed and ground[1] and ground[0] >= jump_tick and upper_footing(ground[2])):
                                water_footing = generation, jump_sequence, deck
                            release_input = False
                            return None
                    if remaining <= 2:
                        return outcome("budget")
                    forward = 1.0
                    if phase in ("await_shelf", "shelf", "stop"):
                        forward = 0.0
                    elif phase in ("shelf_approach", "jump", "air"):
                        forward = .65
                    self._set_facing(-60.0 if phase == "rise" else 0.0, yaw)
                    sneak_changed = (phase == "submerge" and not held_sneak) or phase == "stand"
                    if sneak_changed:
                        self._sneaking = phase == "submerge"
                        held_sneak = True
                    if phase == "prime":
                        self._sprint_key = held_sprint = True
                    release_input = True
                    if phase == "swim_start" and swim_tick is None:
                        self._water_swim_tick = self._tick
                        swim_tick = await self._submit_swim(True, (0.0, forward), constrain_horizontal=constrain,
                                                           before_send=check_follow_target,
                                                           before_direction_submit=target_check)
                    else:
                        tick = await send_input(False, move_vector=(0.0, forward), sneak_changed=sneak_changed,
                                                jump_pressed=phase == "jump", jump_surface=dry_surface,
                                                constrain_horizontal=constrain)
                        if phase == "jump":
                            jump_tick, phase = tick, "air"
                    remaining -= 1
                    submitted += int(forward > 0)
                    if phase == "stand":
                        held_sneak, phase = False, "prime"
                    elif phase == "prime":
                        phase = "swim_start"
                    elif phase == "await_shelf":
                        waiting_for_shelf += 1
                    elif phase == "shelf":
                        wet_ticks += 1
                    elif phase == "stop":
                        settled += 1
                    await asyncio.sleep(.05)
            except _StraightWalkUnsafe:
                return abandon("unknown", "position_changed")
            finally:
                self._water_swim_tick = None
                if release_input:
                    # A contradicted or cancelled leap cannot drive the release
                    # frames with the old predicted vertical impulse.
                    if jump_tick is not None and self._pose_generation == generation:
                        self._finish_jump()
                    use_ground_velocity = False
                if held_sneak:
                    self._sneaking = False
                    if self._pose_generation == generation:
                        self._sneak_release_pending = True
                if held_sprint:
                    self._sprint_key = False
                    self._sprint_release_pending = self._sprinting

        async def descend_stair(source, landing):
            nonlocal accepted_level, remaining, submitted, release_input, use_ground_velocity
            sx, sy, sz = source[0] + .5, source[1] + 1.62, source[2] + .5
            span = abs(landing[0] - source[0]) + abs(landing[2] - source[2])
            dx, dz = (landing[0] - source[0]) / span, (landing[2] - source[2]) / span
            x, y, z = self._input_position
            if (not reached_cell(source, x, z) or not self._at_standing_height(source[1], tolerance=.005)
                    or self._observed_ground is not True or self._teleport_pending is not None):
                return abandon("unknown", "position_changed")
            self._set_facing(0., math.degrees(math.atan2(-dx, dz)))
            first_tick = self._tick
            braking = False
            limited_thrust = False
            start_progress = (x - sx) * dx + (z - sz) * dz
            weak_frames = max(0, 8 - math.ceil(1.5 * max(0., start_progress) / .065))
            for _ in range(40 if span == 3 else 30):
                if (stop := interrupted()) is not None:
                    return stop
                safe = graph.edge(source, landing)
                if safe is not True or not self._standard_ground_motion(blocks):
                    return abandon("unknown" if safe is None else "unreachable", "edge_unavailable")
                x, y, z = self._input_position
                along = (x - sx) * dx + (z - sz) * dz
                across = (x - sx) * dz - (z - sz) * dx
                if self._teleport_pending is not None or abs(across) > .10 or not -.12 <= along <= span + .48:
                    return abandon("unknown", "position_changed")
                ground = self._server_grounding
                if ground is not None:
                    tick, grounded, (gx, gy, gz), _ = ground
                    if (tick >= first_tick and grounded and self._observed_ground is True
                            and self._foot_cell((gx, gy, gz)) == landing
                            and abs(gy - landing[1] - 1.62) < .005
                            and self._at_standing_height(landing[1], tolerance=.005)):
                        braking = True
                        if horizontal_speed() < _REST_SPEED:
                            accepted_level = landing[1]
                            use_ground_velocity = True
                            return None
                if span == 3 and not braking:
                    has_feedback = ground is not None and ground[0] >= first_tick
                    elapsed = self._tick - first_tick
                    # Intermediate corrections must not extend the low-thrust phase.
                    if limited_thrust or (not has_feedback and elapsed >= 12):
                        if (elapsed >= 12 + weak_frames or not graph.in_bounds(landing)
                                or not dry_cruise_stance(landing)):
                            braking = True
                        else:
                            limited_thrust = True
                    if has_feedback and self._tick - ground[0] >= 7:
                        braking = True
                braking |= along >= span - (.30 if span == 3 else .20)
                if remaining <= 0:
                    return outcome("budget")
                if limited_thrust:
                    await send_input(False, move_vector=(0., 0. if braking else .35))
                else:
                    await send_input(not braking)
                remaining -= 1
                submitted += not braking
                release_input = True
                await asyncio.sleep(.05)
            return abandon("unknown", "edge_unavailable")

        async def cross_stair(source, landing):
            nonlocal accepted_level, remaining, submitted, release_input, stair_release_unconfirmed
            tx, ty, tz = landing[0] + .5, landing[1] + 1.62, landing[2] + .5
            x, y, z = self._input_position
            door = graph.is_door(landing)
            source_height = source[1] - (_GRASS_PATH_DROP if door else 0)
            if (not reached_cell(source, x, z) or not self._at_standing_height(source_height, tolerance=.005)
                    or self._observed_ground is not True or self._teleport_pending is not None):
                return abandon("unknown", "position_changed")
            axis = 0 if source[0] != landing[0] else 2
            along, lateral = (tx, tz) if axis == 0 else (tz, tx)
            doorway = None
            if door:
                panel = blocks._open_door_panel(landing)
                if not isinstance(panel, tuple):
                    return abandon("unknown" if panel is None else "unreachable", "edge_unavailable")
                doorway = source, landing, panel
                end = (tx, z) if axis == 0 else (x, tz)
                level = stair_height(blocks, (x, source_height, z), end, axis, doorway=doorway)
                if level is False or level != landing[1]:
                    return abandon("unknown" if level is None else "unreachable", "edge_unavailable")
            yaw = math.atan2(source[0] - landing[0], landing[2] - source[2])
            self._set_facing(0., math.degrees(yaw))
            bank_tick = None
            moved = door and release_input
            move_ground = None
            silent_ascent = True
            generation = self._pose_generation
            binding = self.packets.protocol.binding

            def track_ground(raw):
                nonlocal move_ground, silent_ascent
                if raw.packet_id in (binding.ServerPlayerPostMovePositionPacket.ID,
                                     binding.CorrectPlayerMovePredictionPacket.ID):
                    move_ground = None
                    silent_ascent = False
                if raw.packet_id != binding.MovePlayerPacket.ID:
                    return
                packet = self.packets.protocol.decode(raw)
                if int(packet.player_id) != self.player_id:
                    return
                move_ground = None
                silent_ascent = False
                tick = int(packet.tick)
                if (0 < tick < self._tick and tick > self._last_correction_tick and packet.on_ground
                        and int(packet.reset_position) == 0 and not packet.riding_id):
                    pos = (float(packet.pos.x), float(packet.pos.y), float(packet.pos.z))
                    observation = self.position_observation
                    if (observation is not None and observation.source == "MovePlayer"
                            and observation.position == pos and math.dist(pos, (tx, ty, tz)) < .1):
                        # The send reserves this tick before the transport can deliver feedback.
                        move_ground = tick, observation

            class UnsafeStep(Exception):
                pass

            def edge_status():
                safe = graph.edge(source, landing)
                if safe is True and doorway is not None:
                    return blocks._open_door_panel(landing) == doorway[2]
                return safe

            def walk_height(next_x, next_z):
                x, y, z = self._input_position
                units = 16 if door else 2
                feet = round((y - 1.62) * units) / units
                if abs(y - 1.62 - feet) > .005 or not source_height <= feet <= landing[1]:
                    raise UnsafeStep("unknown")
                origin = (x, feet, z)
                if door:
                    if (self._observed_ground is not True or self._teleport_pending is not None
                            or self._pose_generation != generation
                            or not self._at_standing_height(feet, tolerance=.005)):
                        raise UnsafeStep("unknown")
                    standing = stair_height(blocks, origin, (x, z), axis, doorway=doorway)
                    if standing is False or standing != feet:
                        raise UnsafeStep("unreachable" if standing is False else "unknown")
                level = stair_height(blocks, origin, (next_x, next_z), axis, doorway=doorway)
                if level is None or level is False or level > landing[1]:
                    raise UnsafeStep("unknown" if level is None else "unreachable")
                return level + 1.62

            def check_coast(origin, proposal):
                x, z = (origin[i] + (proposal[i] - origin[i]) / (1 - _GROUND_FRICTION) for i in (0, 2))
                walk_height(x, z)

            validate = check_coast if door else None
            released = False

            async def release_stair_input():
                nonlocal remaining, released
                # Terminal neutral input is allowed after the frame budget.
                for _ in range(2):
                    if not can_release_input() or (not door and expired()):
                        break
                    try:
                        if door and (edge_status() is not True or not self._standard_ground_motion(blocks)):
                            raise UnsafeStep
                        await self._send_input(False, move_vector=(0., 0.), walk_height=walk_height,
                                               validate_step=validate)
                    except UnsafeStep:
                        # Release keys without projecting travel into unverified geometry.
                        await self._send_input(False)
                    released = True
                    remaining -= 1

            failure = None
            unsubscribe = self.packets.subscribe_raw(track_ground)
            try:
                while True:
                    stop = interrupted()
                    if stop is not None:
                        return stop
                    safe = edge_status()
                    if safe is not True or not self._standard_ground_motion(blocks):
                        return abandon("unknown" if safe is None else "unreachable", "edge_unavailable")
                    x, y, z = self._input_position
                    grounded = self._server_grounding
                    if bank_tick is not None:
                        if door:
                            try:
                                walk_height(x, z)
                            except UnsafeStep as error:
                                return abandon(str(error), "position_changed")
                        observed_landing = (move_ground is not None and move_ground[0] >= bank_tick
                                            and move_ground[1] is self.position_observation
                                            or grounded is not None and grounded[0] >= bank_tick and grounded[1]
                                            and (not door or self.position is grounded[2])
                                            and math.dist(grounded[2], (tx, ty, tz)) < .1)
                        # A full-width bank can support a settled, uninterrupted ascent
                        # even when the server sends no new pose acknowledgement.
                        stopped_on_bank = (silent_ascent and self._tick - bank_tick == 7
                                           and (not door or self._pose_generation == generation)
                                           and self._teleport_pending is None
                                           and self._at_standing_height(landing[1], tolerance=.005)
                                           and math.hypot(x - tx, z - tz) < .05
                                           and stair_height(blocks, (x, landing[1], z), (x, z), axis,
                                                            doorway=doorway) == landing[1])
                        if ((observed_landing or stopped_on_bank) and self._observed_ground is True
                                and math.dist((x, y, z), (tx, ty, tz)) < .1
                                and horizontal_speed() < _REST_SPEED):
                            accepted_level = landing[1]
                            moved = False
                            return None
                        if self._tick - bank_tick > 6:
                            return abandon("unknown", "edge_unavailable")
                    if remaining <= 0:
                        return outcome("budget")
                    across = z if axis == 0 else x
                    if bank_tick is None and abs(across - lateral) >= .1:
                        return abandon("unreachable", "position_changed")
                    # Revalidate the actual corrected stripe; do not steer sideways over a tread.
                    directions = ((0., 0.) if bank_tick is not None else self._ground_target_directions(
                        tx - x if axis == 0 else 0., tz - z if axis == 2 else 0., yaw))
                    if directions is None:
                        return abandon("unknown", "edge_unavailable")
                    frame_tick = self._tick
                    try:
                        tick = await send_input(False, move_vector=directions, walk_height=walk_height,
                                                validate_step=validate)
                    except UnsafeStep as error:
                        return abandon(str(error), "edge_unavailable")
                    except (Exception, asyncio.CancelledError):
                        moved |= door and self._tick != frame_tick and directions != (0., 0.)
                        raise
                    remaining -= 1
                    moved = directions != (0., 0.)
                    if moved:
                        submitted += 1
                    if (bank_tick is None and abs(self._input_position[axis] - along) < .05
                            and abs(self._input_position[1] - ty) < .005):
                        bank_tick = tick
                    await asyncio.sleep(.05)
            except (Exception, asyncio.CancelledError) as error:
                failure = error
                raise
            finally:
                unsubscribe()
                release_input = False
                if moved:
                    if not door:
                        await release_stair_input()
                    else:
                        # Like sign cleanup, an interrupted action can send on a ready writer.
                        cleanup = asyncio.timeout(0) if failure is not None else asyncio.timeout_at(deadline)
                        try:
                            async with cleanup:
                                await release_stair_input()
                        except (Exception, asyncio.CancelledError) as error:
                            if failure is not None:
                                failure.add_note(f"navigation stair input release failed: {error!r}")
                            elif not (isinstance(error, TimeoutError) and cleanup.expired()):
                                if not released:
                                    error.add_note("navigation stair input release was not confirmed")
                                raise
                        finally:
                            stair_release_unconfirmed = not released

        async def cross_lower_slab_lane(source, landing, *, continuation=None):
            nonlocal remaining, submitted, release_input, use_ground_velocity
            sx, sy, sz = source
            lx, _, lz = landing
            span = abs(lx - sx) + abs(lz - sz)
            dx, dz = (lx - sx) // span, (lz - sz) // span
            min_ticks = _LOWER_SLAB_MIN_TICKS + 9 * max(0, span - 4)
            heading = math.degrees(math.atan2(-dx, dz))
            bank_eye = sy + 1.62
            slab_eye = bank_eye - 0.5
            wire_eye = float(self.packets.protocol.binding.Vec3(y=bank_eye).y)
            wire_step = math.ldexp(1.0, math.frexp(wire_eye)[1] - 24)
            strip_margin = 0.5 - _PLAYER_HALF_WIDTH
            first_slab_footing = 0.5 + _PLAYER_HALF_WIDTH
            exit_column = span - 0.5
            exit_overlap = exit_column - _PLAYER_HALF_WIDTH
            landing_target = (sy, frozenset({(lx, lz)}))
            proposals = {}
            low_tick = exit_tick = None
            short_bank_overlap = False
            departed = False
            neutral_frames = settled_frames = 0
            settled_at = None

            def progress(position):
                return (position[0] - sx - 0.5) * dx + (position[2] - sz - 0.5) * dz

            def in_travel(position):
                x, y, z = position
                lateral = x - sx - 0.5 if dz else z - sz - 0.5
                return (abs(lateral) <= strip_margin
                        and -strip_margin <= progress(position) <= span + strip_margin
                        and slab_eye - 0.05 <= y <= bank_eye + 0.05)

            def on_exit(position):
                return progress(position) >= exit_column and abs(position[1] - bank_eye) <= 0.05

            def on_short_bank_overlap(position):
                return (span == 3 and progress(position) >= exit_column - _PLAYER_HALF_WIDTH / 2
                        and abs(position[1] - bank_eye) <= 0.05)

            def confirmed_runout():
                first = (lx + dx, sy, lz + dz)
                ground = self._server_grounding
                return (ordinary_land and continuation == first and walk_leg(landing, first) is True
                        and dry_surface_level(first) is not None and ground is not None and ground[1]
                        and ground[0] >= exit_tick and self.position is ground[2]
                        and at_center(landing, ground[2][0], ground[2][2]))

            def observe(tick, on_ground, position, _vertical_delta):
                nonlocal low_tick, exit_tick, short_bank_overlap, departed
                if departed or not proposals:
                    return
                proposal = self._input_position if tick is None else proposals.get(tick)
                if proposal is None:
                    return
                if (not in_travel(position)
                        or math.hypot(position[0] - proposal[0], position[2] - proposal[2]) > _PLAYER_HALF_WIDTH):
                    departed = True
                    return
                along = progress(position)
                over_slabs = first_slab_footing <= along <= exit_overlap
                at_bank_height = abs(position[1] - bank_eye) <= 0.05
                if exit_tick is not None:
                    departed = on_ground is False or not (
                        on_exit(position) or (short_bank_overlap and on_short_bank_overlap(position))
                    )
                elif low_tick is not None and on_ground and over_slabs and at_bank_height:
                    # A grounded position report can contradict the low footing without a client tick.
                    departed = True
                if tick is None or not on_ground or departed:
                    return
                if abs(position[1] - slab_eye) <= 0.05:
                    if over_slabs:
                        low_tick = tick
                    else:
                        departed = True
                elif low_tick is None and on_short_bank_overlap(position):
                    # A short crossing can reach the verified far bank before
                    # stock BDS sends any low-slab correction. Its typed shore
                    # report authorizes centering, not arrival by itself.
                    short_bank_overlap = True
                    exit_tick = tick
                elif at_bank_height and low_tick is not None and low_tick < tick and along > exit_overlap:
                    # The footprint can step up before its center reaches the exit column.
                    if along >= exit_column:
                        exit_tick = tick
                elif low_tick is not None or not at_bank_height or along > first_slab_footing:
                    departed = True

            def register_step(_origin, position):
                if not in_travel(position):
                    raise _LowerSlabDeparture
                # send() can synchronously dispatch a correction for the tick it is submitting.
                proposals[self._tick] = position

            def can_brake():
                if (departed or self._teleport_pending is not None or graph.edge(source, landing) is not True
                        or not self._standard_ground_motion(blocks)):
                    return False
                x, y, z = self._input_position
                vx, _, vz = self._velocity
                return in_travel((x, y, z)) and in_travel((x + vx, y, z + vz))

            self._observe_travel_position = observe
            try:
                async with release_on_exit(budgeted=True, guard=can_brake):
                    while True:
                        result = interrupted()
                        if result is not None:
                            return result
                        if departed or (proposals and self._teleport_pending is not None):
                            return abandon("unreachable", "position_changed")
                        status = stance_failure(graph.edge(source, landing), self._standard_ground_motion(blocks))
                        if status is not None:
                            return abandon(status, "edge_unavailable")

                        position = self._input_position
                        x, y, z = position
                        vx, _, vz = self._velocity
                        still = max(abs(vx), abs(vz)) < _REST_SPEED
                        if not proposals:
                            if (remaining < min_ticks
                                    or (deadline is not None and loop.time() + min_ticks * 0.05 > deadline)):
                                return outcome("budget")
                            observed = self.position
                            walked_here = (self._pending_landing is None and self._fall_velocity is None
                                           and self._at_standing_height(sy, tolerance=.001)
                                           and walked_flat_to(source, observed, mixed_surfaces=True))
                            observed_here = (observed is not None and at_center(source, observed[0], observed[2])
                                             and y == observed[1] and (self._ground_correction_tick is not None
                                                                      or abs(y - wire_eye) <= wire_step))
                            if (not self._at_standing_height(sy) or self._observed_ground is False or not still
                                    or not at_center(source, x, z) or not (observed_here or walked_here)):
                                return abandon("unknown", "edge_unavailable")
                            if self._teleport_pending is not None or self._jump_was_pressed:
                                await send_input(False, move_vector=(0.0, 0.0))
                                remaining -= 1
                                await asyncio.sleep(0.05)
                                continue
                            use_ground_velocity = True
                        elif not in_travel(position):
                            return abandon("unreachable", "position_changed")

                        resting_on_exit = (exit_tick is not None and self._observed_ground is True and still
                                           and on_exit(position) and at_center(landing, x, z))
                        if resting_on_exit:
                            if settled_at is None or math.dist(position, settled_at) > 0.025:
                                settled_at, settled_frames = position, 0
                            if confirmed_runout() or settled_frames >= _LOWER_SLAB_SETTLE_FRAMES:
                                self._pending_landing = None
                                return None
                        else:
                            settled_at, settled_frames = None, 0
                        if remaining <= 0:
                            return outcome("budget")
                        if neutral_frames >= _LOWER_SLAB_NEUTRAL_LIMIT:
                            return abandon("unknown", "edge_unavailable")

                        # Aim for the first bank's center including the distance of an ordinary release.
                        coast = (vx * dx + vz * dz) * _GROUND_FRICTION / (1 - _GROUND_FRICTION)
                        distance = span - progress(position) - coast
                        forward = 0.0 if abs(distance) <= 0.025 else max(-0.22, min(0.55, distance * 1.8))
                        self._set_facing(0.0, heading)
                        await send_input(False, move_vector=(0.0, forward), validate_step=register_step,
                                         landing_target=landing_target if not proposals else None)
                        remaining -= 1
                        submitted += int(abs(forward) > 0.01)
                        release_input = forward != 0.0
                        neutral_frames = 0 if release_input else neutral_frames + 1
                        settled_frames = settled_frames + 1 if resting_on_exit and not release_input else 0
                        await asyncio.sleep(0.05)
            except _LowerSlabDeparture:
                return abandon("unreachable", "position_changed")
            finally:
                self._observe_travel_position = None
                release_input = False

        # Preserve scheduling slack and the established two neutral release frames.
        parkour_control_deadline = None if deadline is None else deadline - 3 * TICK_PERIOD_NS / 1e9

        def check_control_budget(until):
            if until is not None and loop.time() >= until:
                raise _WalkInterrupted(outcome("budget"))

        @asynccontextmanager
        async def control_window(until):
            if self._stop_requested:
                raise _WalkInterrupted(outcome("stopped"))
            check_control_budget(until)
            budget = asyncio.timeout_at(until)
            operation_error = None
            try:
                async with budget:
                    self._parkour_control = budget
                    try:
                        yield
                    except TimeoutError as error:
                        operation_error = error
                        raise
                    finally:
                        self._parkour_control = None
            except TimeoutError as error:
                if error is operation_error or not budget.expired():
                    raise
                status = "stopped" if self._stop_requested else "budget"
                raise _WalkInterrupted(outcome(status)) from error

        async def cross_parkour(source, landing):
            nonlocal remaining, submitted, release_input, use_ground_velocity

            lane = _parkour_lane(source, landing)
            assert lane is not None
            runway = lane[:3]
            landing_columns = frozenset({(landing[0], landing[2])})
            dx, dz = lane[1][0] - source[0], lane[1][2] - source[2]
            yaw = math.atan2(-dx, dz)
            heading = math.degrees(yaw)
            level = source[1]
            position = self._input_position
            if (self._teleport_pending is not None or self._jump_was_pressed
                    or not self._at_standing_height(level, tolerance=.001)
                    or self._observed_ground is False or self._pending_landing is not None
                    or self._position_sequence == self._external_motion_position_sequence
                    or not at_center(source, position[0], position[2]) or horizontal_speed() >= _REST_SPEED):
                return abandon("unknown", "position_changed")
            # Reserve the full run-up, flight, and coast before driving toward the lip.
            reserved = 34
            if remaining < reserved or (deadline is not None and loop.time() + reserved * .05 > deadline):
                return outcome("budget")

            sent_tick = sprint_tick = self._tick
            pose = self._pose_generation, self._last_correction_tick, self.position
            prediction_revision = self._prediction_pose_revision
            airborne = touched = settled = False
            drive_frames = None
            air_frame = 0
            previous_drive = False
            send_deadline = None
            self._sprint_key = True
            use_ground_velocity = True

            def feet(point):
                return point[0], point[1] - 1.62, point[2]

            def runway_support(point):
                return any(_parkour_top_support(blocks, cell, point[0], point[2]) is True for cell in runway)

            def validate(origin, proposal):
                nonlocal touched
                start, end = feet(origin), feet(proposal)
                lateral = (end[0] - source[0] - .5) * dz - (end[2] - source[2] - .5) * dx
                if abs(lateral) > .18:
                    raise _StraightWalkUnsafe
                if airborne and not touched and self._jump_velocity < 0 and end[1] <= level + .001:
                    end = end[0], start[1] + self._jump_velocity, end[2]
                    contact = _parkour_touchdown(blocks, landing, start, end)
                    if contact is False or contact is None:
                        raise _StraightWalkUnsafe
                    touched = True
                elif blocks._flight_clearance(start, end) is not True:
                    raise _StraightWalkUnsafe
                if touched:
                    if _parkour_top_support(blocks, landing, end[0], end[2]) is not True:
                        raise _StraightWalkUnsafe
                elif not airborne:
                    if not runway_support(end):
                        raise _StraightWalkUnsafe
                    # Keep sufficient runway to release safely if the jump is declined.
                    stop = (start[0] + (end[0] - start[0]) / (1 - _GROUND_FRICTION), level,
                            start[2] + (end[2] - start[2]) / (1 - _GROUND_FRICTION))
                    if not runway_support(stop):
                        raise _StraightWalkUnsafe
                check_control_budget(send_deadline)

            try:
                while True:
                    if (result := interrupted()) is not None:
                        return result
                    self._require_follow_reader()
                    if (pose != (self._pose_generation, self._last_correction_tick, self.position)
                            or prediction_revision != self._prediction_pose_revision
                            or self._teleport_pending is not None or self._tick != sent_tick):
                        return abandon("unknown", "position_changed")
                    if remaining <= 0:
                        return outcome("budget")
                    if (graph.parkour_edge(source, landing) is not True
                            or not self._parkour_motion(blocks, sprint_tick)):
                        return abandon("unknown", "edge_unavailable")
                    x, y, z = self._input_position
                    if touched and _parkour_goal_stop(blocks, landing, feet(self._input_position), self._velocity) is True:
                        if self._sprint_key or self._sprinting or self._jump_was_pressed:
                            return abandon("unknown", "edge_unavailable")
                        settled = True
                        release_input = False
                        self._pending_landing = None
                        return None
                    jump = False
                    if not airborne:
                        progress = (x - source[0] - .5) * dx + (z - source[2] - .5) * dz
                        if progress >= 1.90:
                            if (progress > 2.24 or horizontal_speed() < .14 or self._observed_ground is False
                                    or not math.isclose(self._movement_speed, .13, abs_tol=1e-6)
                                    or not runway_support(self._input_position)):
                                return abandon("unknown", "edge_unavailable")
                            launch = (x, float(level), z)
                            for frames in (10, 9, 8, 11, 7):
                                predictions = (
                                    _parkour_predict_jump(blocks, launch, self._velocity, yaw, landing, count, speed)
                                    for count in (frames, frames + 1) for speed in (.10, .13)
                                )
                                if all(point is not None for point in predictions):
                                    drive_frames = frames
                                    break
                            if drive_frames is None:
                                return abandon("unknown", "edge_unavailable")
                            jump = airborne = True
                    drive = not airborne or air_frame < drive_frames
                    if not drive and self._sprint_key:
                        self._sprint_key = False
                        self._sprint_release_pending = self._sprinting
                    if drive and remaining < 3:
                        return outcome("budget")
                    send_deadline = (parkour_control_deadline
                                     if drive or previous_drive or self._sprinting or self._jump_was_pressed else None)
                    self._set_facing(0., heading)
                    release_input = True
                    async with control_window(send_deadline):
                        submitted_tick = await send_input(
                            False, move_vector=(0., float(drive)), jump_pressed=jump, validate_step=validate,
                            landing_target=(level, landing_columns) if jump else None, track_controls=True,
                        )
                    previous_drive = drive
                    sent_tick = submitted_tick + 1
                    remaining -= 1
                    submitted += int(drive)
                    air_frame += int(airborne)
                    wait_deadline = parkour_control_deadline if drive or self._sprinting or self._jump_was_pressed else None
                    async with control_window(wait_deadline):
                        await asyncio.sleep(.05)
            except _StraightWalkUnsafe:
                return abandon("unknown", "edge_unavailable")
            finally:
                if not settled:
                    self._sprint_key = False
                    self._sprint_release_pending |= self._sprinting
                    if airborne:
                        use_ground_velocity = False

        async def cross_parkour_chain(source, landing, chain):
            nonlocal remaining, submitted, release_input, use_ground_velocity

            position = self._input_position
            prediction_pose = self._ordinary_prediction_pose()
            supported_arrival = (source in parkour_ground_cells and parkour_pose_stamp() == parkour_landing_stamp
                                 and self._jump_floor_y is None and abs(position[1] - source[1] - 1.62) <= .001)
            standing = (supported_arrival or (self._observed_ground is True
                                              and self._at_standing_height(source[1], tolerance=.001)))
            if (self._teleport_pending is not None or self._jump_was_pressed
                    or self._jump_start_tick is not None or self._pending_landing is not None
                    or prediction_pose is None or self._position_sequence == self._external_motion_position_sequence
                    or not standing
                    or not at_center(source, position[0], position[2]) or horizontal_speed() >= _REST_SPEED):
                return abandon("unknown", "position_changed")
            # Two stock flights plus the runway, the handoff and a grounded coast.
            reserved = 2 * _PARKOUR_FLIGHT_LIMIT + 14
            if remaining < reserved or (deadline is not None and loop.time() + reserved * .05 > deadline):
                return outcome("budget")
            def feet(eye):
                return eye[0], eye[1] - 1.62, eye[2]

            level = feet(position)[1]
            yaw = chain.first_yaw
            if yaw is None:
                yaw = math.atan2(source[0] - chain.middle[0], chain.middle[2] - source[2])
            pose = _ParkourChainPose(feet(position), self._velocity)
            generation, correction, observed = self._pose_generation, self._last_correction_tick, self.position
            correction_count = self._correction_count
            position_sequence = self._position_sequence
            sent_tick = sprint_tick = self._tick
            history: dict[int, tuple[_ParkourChainInput, _ParkourChainPose]] = {}
            slot = perf_counter_ns()
            settled = False
            second_yaw = yaw
            second_drive_frames = 1
            second_launch_tick = confirmed_after = None
            middle_touched = final_touched = False
            middle_hold_sent = False
            silent = True
            silent_rebased = False
            last_submitted_direction = False
            rest_frames = 0
            landing_columns = frozenset({(landing[0], landing[2])})

            def controls_pending():
                return last_submitted_direction or self._sprinting or self._jump_was_pressed

            def neutral_stop(start, *, finish_driving=False):
                for tick in range(sent_tick, sent_tick + _PARKOUR_FLIGHT_LIMIT):
                    drive = float(finish_driving and tick - second_launch_tick < second_drive_frames)
                    frame = _ParkourChainInput(second_yaw, drive, self._movement_speed)
                    start = frame.advance(blocks, chain.runway, level, tick, start)
                    if start is None:
                        return None
                    if start.launch_tick is None:
                        return _parkour_predict_stop(blocks, landing, start.feet, start.velocity, frame.yaw, frame.speed)
                return None

            def preserves_landing_margin(committed, point, velocity, replayed):
                sustained = second_drive_frames > 2
                reference = neutral_stop(pose, finish_driving=sustained)
                if reference is None:
                    return False
                corrected_stop = neutral_stop(replayed, finish_driving=sustained)
                if corrected_stop is None:
                    return False
                if sustained:
                    # Recheck the remaining drive and require full support even between the two stops.
                    x, _, z = reference
                    nx, _, nz = corrected_stop
                    return (blocks._flight_clearance(reference, corrected_stop) is True
                            and all(blocks._parkour_support(cell) is True for cell in
                                    _walking_sweep(landing[1] - 1, x, z, nx - x, nz - z)))
                for axis in (0, 2):
                    drift = abs(point[axis] - committed.feet[axis])
                    drift += (abs(velocity[axis] - committed.velocity[axis]) + _REST_SPEED) / (1 - _AIR_FRICTION)
                    inset = _PLAYER_HALF_WIDTH + drift
                    if not landing[axis] + inset < reference[axis] < landing[axis] + 1 - inset:
                        return False
                return _walking_footprint(landing[1], corrected_stop[0], corrected_stop[2]) == {landing}

            def replay_correction():
                nonlocal pose, correction, correction_count, observed, position_sequence, silent, silent_rebased
                nonlocal confirmed_after, final_touched, rest_frames
                current_pose = self._ordinary_prediction_pose()
                if (generation != self._pose_generation or self._teleport_pending is not None
                        or current_pose is None or current_pose[:2] != prediction_pose[:2]):
                    return False
                new_corrections = self._correction_count - correction_count
                if (second_launch_tick is not None
                        and (new_corrections > 1 or (new_corrections and self._last_correction_tick == correction))):
                    # The ordinary observer exposes only the latest accepted correction.
                    silent = False
                correction_count = self._correction_count
                latest_sequence = self._position_sequence
                if self._last_correction_tick == correction:
                    if new_corrections:
                        final_touched = False
                        rest_frames = 0
                    return self.position is observed and latest_sequence == position_sequence
                feedback = self._server_grounding
                if (feedback is None or feedback[0] != self._last_correction_tick or self.position is not feedback[2]
                        or not correction < feedback[0] < sent_tick or feedback[0] not in history):
                    return False
                if latest_sequence != position_sequence + 1:
                    # The correction replaced another position that this action did not consume.
                    silent = False
                tick, grounded, corrected, velocity = feedback
                _, committed = history[tick]
                point = feet(corrected)
                if (grounded != (committed.launch_tick is None) or not all(map(math.isfinite, (*point, *velocity)))
                        or blocks._flight_clearance(point, point) is not True):
                    return False
                confirms_landing = (grounded and second_launch_tick is not None and tick > second_launch_tick
                                    and committed.platform == landing)
                if grounded:
                    supports = chain.runway if committed.platform is None else (committed.platform,)
                    if (abs(point[1] - level) > .001
                            or (confirms_landing and _block_column(point[0], point[2]) != (landing[0], landing[2]))
                            or not any(_parkour_top_support(blocks, cell, point[0], point[2]) is True
                                       for cell in supports)):
                        return False
                    # Vanilla can report idle gravity on a grounded correction.
                    velocity = (velocity[0], 0., velocity[2])
                elif not level < point[1] <= level + 1.30:
                    return False
                replayed = replace(committed, feet=point, velocity=velocity, rise=velocity[1])
                rebuilt = {}
                for index in range(tick + 1, sent_tick):
                    if index not in history:
                        return False
                    frame, _ = history[index]
                    replayed = frame.advance(blocks, chain.runway, level, index, replayed)
                    if replayed is None:
                        return False
                    rebuilt[index] = frame, replayed
                if second_launch_tick is not None and tick >= second_launch_tick and not grounded:
                    confirmed_after = None
                    # Require a new descending submission after the unique compatible airborne rebase.
                    if (silent and not silent_rebased and new_corrections == 1 and not final_touched
                            and committed.platform == replayed.platform == landing
                            and committed.launch_tick == replayed.launch_tick == second_launch_tick
                            and committed.rise > 0 and velocity[1] > 0
                            and abs(point[1] - committed.feet[1]) <= _POSE_TOLERANCE
                            and abs(velocity[1] - committed.rise) <= _POSE_TOLERANCE
                            and not any(frame.launch_to is not None or frame.direction and (
                                second_drive_frames <= 2 or frame.direction != 1. or frame.yaw != second_yaw
                                or index - second_launch_tick >= second_drive_frames
                            ) for index, (frame, _) in rebuilt.items())
                            and preserves_landing_margin(committed, point, velocity, replayed)):
                        silent_rebased = True
                    else:
                        silent = False
                history.clear()
                history.update(rebuilt)
                pose, correction, observed = replayed, tick, corrected
                position_sequence = latest_sequence
                if confirms_landing:
                    confirmed_after = sent_tick
                else:
                    # History replay can reconstruct contact, but cannot submit it again.
                    final_touched = False
                rest_frames = 0
                x, y, z = pose.feet
                self._set_input_origin((x, y + 1.62, z))
                self._velocity = pose.velocity
                self._jump_start_tick = pose.launch_tick
                self._jump_floor_y = level + 1.62 if pose.launch_tick is not None else None
                self._jump_velocity = pose.rise
                return True

            def finish_from(point, velocity):
                return _parkour_second_launch(blocks, chain.middle, landing, point, velocity,
                                               chain.second_drive_limit, full_support=chain.second_drive_limit > 1)

            def finish_after_hold(pose):
                return _parkour_second_launch(blocks, chain.middle, landing, pose.feet, pose.velocity,
                                               max(2, chain.second_drive_limit), full_support=True)

            def first_jump_is_safe():
                contacts = _parkour_first_contacts(blocks, pose, yaw, chain.middle)
                return bool(contacts) and all(finish_from(*contact) is not None for contact in contacts)

            def checked_middle_hold(speed):
                # Keep the second flight, settle checks and release within the original budget.
                reserve = _PARKOUR_FLIGHT_LIMIT + 2 * _GAP_SETTLE_FRAMES + 4
                if (middle_hold_sent or remaining < reserve or (deadline is not None
                        and loop.time() + reserve * TICK_PERIOD_NS / 1e9 > deadline)):
                    return None
                def second_after(hold):
                    after = hold.advance(blocks, chain.runway, level, sent_tick, pose)
                    if after is not None and _parkour_runway_coast(blocks, (chain.middle,), after):
                        return finish_after_hold(after)
                    return None

                neutral = _ParkourChainInput(yaw, 0., speed)
                if (finish := second_after(neutral)) is None:
                    return None
                if finish[1] > 2:
                    # For a sustained second jump, keep sprint through the grounded handoff
                    # when both observed speeds admit a shorter flight input and a safe stop.
                    forward = _ParkourChainInput(yaw, _SPRINT_FORWARD_THRESHOLD, speed)
                    if all((next_finish := second_after(replace(forward, speed=value))) is not None
                           and next_finish[1] < finish[1] for value in (.10, .13)):
                        return forward
                return neutral

            self._sprint_key = True
            use_ground_velocity = True
            try:
                while True:
                    wait_deadline = parkour_control_deadline if controls_pending() else None
                    async with control_window(wait_deadline):
                        slot = await wait_walk_slot(slot)
                        check_control_budget(wait_deadline)
                    if (result := interrupted()) is not None:
                        return result
                    self._require_follow_reader()
                    if self._tick != sent_tick or not replay_correction():
                        return abandon("unknown", "position_changed")
                    if (not self._parkour_motion(blocks, sprint_tick)
                            or _parkour_top_support(blocks, chain.middle, chain.middle[0] + .5,
                                                    chain.middle[2] + .5) is not True
                            or _parkour_top_support(blocks, landing, landing[0] + .5, landing[2] + .5) is not True):
                        return abandon("unknown", "edge_unavailable")

                    point = pose.feet
                    grounded = pose.launch_tick is None
                    resting = (pose.platform == landing and grounded
                               and _parkour_goal_stop(blocks, landing, point, pose.velocity) is True
                               and not (self._sprint_key or controls_pending()))
                    if not resting:
                        rest_frames = 0
                    pending = (second_launch_tick, landing[1], landing_columns)
                    confirmed = confirmed_after is not None and sent_tick > confirmed_after
                    silent_arrival = (silent and final_touched and rest_frames >= _GAP_SETTLE_FRAMES
                                      and self._pending_landing == pending
                                      and _parkour_supported_footprint(blocks, landing, point))
                    if resting and (confirmed or silent_arrival):
                        settled = True
                        release_input = False
                        if self._pending_landing == pending:
                            self._pending_landing = None
                        self._velocity = (0., 0., 0.)
                        return None
                    if rest_frames >= 2 * _GAP_SETTLE_FRAMES:
                        return abandon("unknown", "landing_unconfirmed")
                    if remaining <= 0:
                        return outcome("budget")
                    speed = self._movement_speed
                    holding_middle = False
                    if pose.platform is None:
                        frame = _ParkourChainInput(yaw, 1., speed)
                        if sent_tick - sprint_tick >= _PARKOUR_RUNUP_LIMIT:
                            return abandon("unknown", "edge_unavailable")
                        if ((chain.second_drive_limit > 1 or _block_column(point[0], point[2]) != (source[0], source[2]))
                                and math.isclose(speed, .13, abs_tol=1e-6) and first_jump_is_safe()):
                            frame = replace(frame, launch_to=chain.middle)
                    elif pose.platform == chain.middle:
                        frame = _ParkourChainInput(yaw, 1., speed)
                        if grounded:
                            if not middle_touched:
                                return abandon("unknown", "landing_unconfirmed")
                            if middle_hold_sent:
                                finish = finish_after_hold(pose)
                                if finish is None:
                                    return abandon("unknown", "edge_unavailable")
                                second_yaw, second_drive_frames = finish
                                frame = _ParkourChainInput(second_yaw, 1., speed, landing)
                            elif (finish := finish_from(point, pose.velocity)) is not None:
                                second_yaw, second_drive_frames = finish
                                hold = checked_middle_hold(speed)
                                holding_middle = hold is not None
                                frame = hold or _ParkourChainInput(second_yaw, 1., speed, landing)
                            else:
                                next_pose = frame.advance(blocks, chain.runway, level, sent_tick, pose)
                                if next_pose is None or finish_from(next_pose.feet, next_pose.velocity) is None:
                                    return abandon("unknown", "edge_unavailable")
                    elif not grounded and second_launch_tick is not None and sent_tick - second_launch_tick < second_drive_frames:
                        frame = _ParkourChainInput(second_yaw, 1., speed)
                    else:
                        self._sprint_key = False
                        self._sprint_release_pending = self._sprinting
                        frame = _ParkourChainInput(second_yaw, 0., speed)
                        if grounded and not (silent and silent_rebased and confirmed_after is None):
                            coast = _parkour_predict_stop(blocks, landing, point, pose.velocity, second_yaw, speed)
                            full_support = middle_hold_sent or chain.second_drive_limit > 1
                            if (coast is None or pose.velocity[1] < 0 or (full_support
                                    and not _parkour_supported_footprint(blocks, landing, coast))):
                                # At touchdown, prefer a verified stop farther inside the exact cell.
                                stops = [(brake, stop) for brake in _PARKOUR_BRAKES
                                         if (stop := _parkour_predict_stop(
                                             blocks, landing, point, pose.velocity, second_yaw, speed, brake,
                                         )) is not None and (not full_support
                                                              or _parkour_supported_footprint(blocks, landing, stop))]
                                if not stops:
                                    return abandon("unknown", "edge_unavailable")
                                center = (landing[0] + .5, level, landing[2] + .5)
                                brake, _ = min(stops, key=lambda candidate: math.dist(candidate[1], center))
                                frame = replace(frame, direction=brake)

                    if frame.direction and remaining < 3:
                        return outcome("budget")
                    proposal = frame.advance(blocks, chain.runway, level, sent_tick, pose)
                    if proposal is None:
                        return abandon("unknown", "edge_unavailable")
                    if proposal.platform is None and not _parkour_runway_coast(blocks, chain.runway, proposal):
                        return abandon("unknown", "edge_unavailable")

                    target = frame.launch_to
                    # The first neutral frame still releases controls from the prior input.
                    send_deadline = (parkour_control_deadline
                                     if frame.direction or target is not None or controls_pending() else None)

                    def validate(origin, end):
                        if not (math.dist(feet(origin), point) <= .001
                                and math.dist(feet(end), proposal.feet) <= .001):
                            raise _StraightWalkUnsafe
                        check_control_budget(send_deadline)

                    if target is not None and (self._jump_start_tick is not None or self._jump_was_pressed):
                        return abandon("unknown", "position_changed")
                    landing_target = None if target is None else (target[1], frozenset({(target[0], target[2])}))
                    self._set_facing(0., math.degrees(frame.yaw))
                    release_input = True
                    async with control_window(send_deadline):
                        tick = await send_input(
                            False, move_vector=(0., frame.direction), jump_pressed=target is not None,
                            predict_grounded=grounded, validate_step=validate, landing_target=landing_target,
                            track_controls=True,
                        )
                    assert tick == sent_tick
                    last_submitted_direction = bool(frame.direction)
                    history[tick] = frame, proposal
                    if target == landing:
                        second_launch_tick = tick
                    elif holding_middle:
                        middle_hold_sent = True
                    if pose.launch_tick is not None and proposal.launch_tick is None:
                        if proposal.platform == chain.middle:
                            middle_touched = True
                        elif proposal.platform == landing:
                            final_touched = True
                    if resting and frame.direction == 0.:
                        rest_frames += 1
                    pose = proposal
                    sent_tick, remaining = tick + 1, remaining - 1
                    submitted += int(bool(frame.direction))
                    slot = _next_input_slot(slot, perf_counter_ns())
            except _WalkInterrupted as stop:
                return stop.result
            except _StraightWalkUnsafe:
                return abandon("unknown", "edge_unavailable")
            finally:
                if not settled:
                    self._sprint_key = False
                    self._sprint_release_pending |= self._sprinting
                    use_ground_velocity = False
                    if generation == self._pose_generation and not replay_correction():
                        self._finish_jump()

        def gap_prediction_stamp():
            observation = self.position_observation
            if (self._observed_ground is not True or observation is None
                    or observation.sequence == self._external_motion_position_sequence
                    or observation.source not in ("MovePlayer", "CorrectPlayerMovePrediction")):
                return None
            pose = self._ordinary_prediction_pose()
            if pose is None:
                return None
            return observation, self._correction_count, self._pose_generation, pose

        async def cross_gap(source, landing):
            nonlocal remaining, submitted, release_input, use_ground_velocity
            sx, sy, sz = source
            lx, _, lz = landing
            dx, dz = (lx - sx) // 2, (lz - sz) // 2
            yaw = math.atan2(-dx, dz)
            heading = math.degrees(yaw)
            eye_y = sy + 1.62
            wire_eye_y = float(self.packets.protocol.binding.Vec3(y=eye_y).y)
            wire_height_step = math.ldexp(1.0, math.frexp(wire_eye_y)[1] - 24)
            entry_tick = self._tick
            jump_tick = None
            forward_frames = settled_frames = 0
            settled_at = None
            before_alignment = None
            launch_stamp = descent_floor = None
            silent_contact = False
            silent_settled_frames = 0
            landing_columns = frozenset({(lx, lz)})

            def in_corridor(x, z):
                ox, oz = x - sx - 0.5, z - sz - 0.5
                progress = ox * dx + oz * dz
                lateral = ox if dz else oz
                return abs(lateral) <= 0.20 and -0.20 <= progress <= 2.20

            def on_landing(position):
                return (position is not None and abs(position[1] - eye_y) <= 0.05
                        and self._foot_cell(position) == landing and in_corridor(position[0], position[2]))

            while True:
                result = interrupted()
                if result is not None:
                    return result
                if self._teleport_pending is not None and self._tick > entry_tick:
                    use_ground_velocity = True
                    return "position_changed"
                status = stance_failure(graph.edge(source, landing), self._standard_ground_motion(blocks))
                if status is not None:
                    return abandon(status, "edge_unavailable")
                x, y, z = self._input_position
                from_center_x, from_center_z = x - sx - 0.5, z - sz - 0.5
                if jump_tick is None:
                    if (remaining < _GAP_MIN_TICKS
                            or (deadline is not None and loop.time() + _GAP_MIN_TICKS * 0.05 > deadline)):
                        return outcome("budget")
                    if (self._foot_cell(self._input_position) != source or not self._at_standing_height(sy)
                            or self._observed_ground is False):
                        return abandon("unreachable", "position_changed")
                    self._set_facing(self._rotation[0], heading)
                    still = (math.hypot(from_center_x, from_center_z) <= 0.05
                             and max(abs(self._velocity[0]), abs(self._velocity[2])) < _REST_SPEED)
                    if not still or self._teleport_pending is not None or self._jump_was_pressed:
                        directions = (0.0, 0.0) if self._teleport_pending is not None or self._jump_was_pressed else (
                            self._ground_target_directions(-from_center_x, -from_center_z, yaw)
                        )
                        if directions is None:
                            return abandon("unreachable", "edge_unavailable")
                        if any(directions) or self._velocity[0] or self._velocity[2]:
                            before_alignment = self.position
                        await send_input(False, move_vector=directions)
                        remaining -= 1
                        moving = max(map(abs, directions)) > 0.01
                        submitted += int(moving)
                        release_input |= moving
                        await asyncio.sleep(0.05)
                        continue
                    # A predicted alignment can settle before BDS corrects the player.
                    observed = self.position
                    if observed is None or observed is before_alignment:
                        return abandon("unknown", "edge_unavailable")
                    # Vanilla can report the adjacent float32 value for the stone surface.
                    wire_height_matches = abs(y - wire_eye_y) <= wire_height_step
                    at_rest = horizontal_speed() == 0.0
                    stamp = gap_prediction_stamp() if wire_height_matches and at_rest else None
                    observed_here = (abs(observed[1] - eye_y) <= 0.05
                                     and math.hypot(observed[0] - sx - 0.5, observed[2] - sz - 0.5) <= 0.05)
                    gap_observed_start = walk_origin if gap_offcenter_origin is None else gap_offcenter_origin[0][2]
                    walked_here = (not observed_here and stamp is not None and stamp == gap_walk_origin
                                   and observed is gap_observed_start and y == observed[1]
                                   and gap_side_corridor is None
                                   and (gap_entry_tail is None or (gap_tail_started
                                        and blocks._navigation_terrain_current(gap_entry_tail[-1])))
                                   and self._pending_landing is None and self._fall_velocity is None
                                   and _walking_footprint(sy, x, z) == {source}
                                   and verified_flat_approach(source, observed, carried=gap_offcenter_origin))
                    if not (observed_here or walked_here):
                        return abandon("unknown", "position_changed")
                    if y != observed[1] or (self._ground_correction_tick is None and not wire_height_matches):
                        return abandon("unknown", "edge_unavailable")
                    if walked_here or self._input_position == observed:
                        launch_stamp = stamp
                    launch_args = {}
                    if walked_here and gap_entry_tail is not None:
                        _, _, _, entry_plan, pair, _, entry_reads = gap_entry_tail
                        launch_local = self._input_position

                        def commit_offcenter_gap(_tick):
                            if (not gap_tail_started or active_plan is not entry_plan or pair != (source, landing)
                                    or self._input_position is not launch_local or self.position is not observed
                                    or self._stop_requested or not dimension_is_current() or self._teleport_pending is not None
                                    or self._unconfirmed_ground_release_tick is not None
                                    or self._pending_landing is not None or self._fall_velocity is not None
                                    or self._jump_floor_y is not None or self._jump_was_pressed
                                    or self._sprint_key or self._sprinting or self._sneaking
                                    or any(self._velocity) or not self._standard_ground_motion(blocks)
                                    or gap_prediction_stamp() != stamp or not blocks._navigation_terrain_current(entry_reads)
                                    or not verified_flat_approach(source, observed, carried=gap_offcenter_origin)
                                    or graph.edge(source, landing, allow_ordinary=False) is not True):
                                raise _StraightWalkUnsafe

                        launch_args["on_transport_send"] = commit_offcenter_gap
                    else:
                        launch_local = self._input_position
                        launch_plan = active_plan
                        launch_epoch = self._dimension_epoch
                        launch_generation = self._pose_generation
                        launch_sequence = self._position_sequence
                        launch_revision = self._prediction_pose_revision

                        def commit_centered_gap(_tick):
                            if (active_plan is not launch_plan or self._input_position is not launch_local
                                    or self.position is not observed or self._dimension_epoch != launch_epoch
                                    or self._pose_generation != launch_generation
                                    or self._position_sequence != launch_sequence
                                    or self._prediction_pose_revision != launch_revision or not can_release_input()
                                    or self._stop_requested or expired() or self._teleport_pending is not None
                                    or self._unconfirmed_ground_release_tick is not None
                                    or self._observed_ground is False or not self._standard_ground_motion(blocks)
                                    or graph.edge(source, landing, allow_ordinary=False) is not True):
                                raise _StraightWalkUnsafe

                        launch_args["on_transport_send"] = commit_centered_gap
                    try:
                        jump_tick = await send_input(
                            False, jump_pressed=True, landing_target=(sy, landing_columns), move_vector=(0.0, 1.0),
                            **launch_args,
                        )
                    except _StraightWalkUnsafe:
                        if not launch_args:
                            raise
                        return abandon("unknown", "edge_unavailable")
                    use_ground_velocity = True
                    release_input = True
                    forward_frames = 1
                    remaining -= 1
                    submitted += 1
                    await asyncio.sleep(0.05)
                    continue

                if not in_corridor(x, z) or not eye_y - 0.05 <= y <= eye_y + 1.30:
                    return abandon("unreachable", "position_changed")

                grounding = self._server_grounding
                if (grounding is not None and grounding[1] and self.position is grounding[2]
                        and self._position_sequence != self._external_motion_position_sequence
                        and jump_tick + _GAP_FORWARD_FRAMES <= grounding[0] < self._tick):
                    if not on_landing(grounding[2]):
                        return abandon("unreachable", "position_changed")
                    if (self._observed_ground is True and self._jump_floor_y is None and self._fall_velocity is None
                            and on_landing(self._input_position) and horizontal_speed() < _REST_SPEED):
                        if self.position != settled_at:
                            settled_at, settled_frames = self.position, 0
                        if settled_frames >= _GAP_SETTLE_FRAMES:
                            release_input = False
                            use_ground_velocity = True
                            return None
                    else:
                        settled_at, settled_frames = None, 0
                else:
                    settled_at, settled_frames = None, 0

                if launch_stamp is not None and gap_prediction_stamp() != launch_stamp:
                    launch_stamp = None

                if launch_stamp is not None and descent_floor is not None and self._jump_floor_y is None:
                    # The model clamps to the takeoff height even over the gap. The descending
                    # frame must have reached the far support before the clamp counts as contact.
                    along = (x - lx - 0.5) * dx + (z - lz - 0.5) * dz
                    silent_contact = (y == descent_floor and along > -0.5 - _PLAYER_HALF_WIDTH
                                      and landing in _walking_footprint(sy, x, z))
                silent_resting = (launch_stamp is not None and silent_contact and self._jump_floor_y is None
                                  and horizontal_speed() < _REST_SPEED and _walking_footprint(sy, x, z) == {landing})
                if silent_resting:
                    if (silent_settled_frames >= _GAP_SETTLE_FRAMES and self._pending_landing is not None
                            and self._pending_landing[0] == jump_tick):
                        self._pending_landing = None
                        release_input = False
                        return None
                else:
                    silent_settled_frames = 0

                if remaining <= 0:
                    return outcome("budget")
                forward = forward_frames < _GAP_FORWARD_FRAMES
                if forward:
                    self._set_facing(self._rotation[0], heading)
                floor = self._jump_floor_y
                descent_floor = (floor if launch_stamp is not None and floor is not None and y > floor
                                 and self._jump_start_tick == jump_tick and self._jump_velocity < 0 else None)
                await send_input(False, move_vector=(0.0, float(forward)))
                remaining -= 1
                if forward:
                    forward_frames += 1
                    submitted += 1
                elif settled_at is not None:
                    settled_frames += 1
                if not forward and silent_resting:
                    silent_settled_frames += 1
                await asyncio.sleep(0.05)

        async def cross_ordinary(edge, landing, *, axial_source=None, departure=None, contact_ascent=False,
                                 supported_drop=False, supported_ascent=False):
            nonlocal accepted_level, remaining, submitted, release_input, use_ground_velocity
            nonlocal release_ground_step, release_walk_height
            contact = self._idle_contact_at(blocks)
            if contact is not None:
                start = self._foot_cell(contact.position)
                rise = (contact_ascent and landing[1] - start[1] == 1
                        and abs(landing[0] - start[0]) + abs(landing[2] - start[2]) == 1)
                if edge.kind != "jump" or not (self._adjacent_contact_jump(start, landing) or rise):
                    return "landing_unconfirmed"
            generation = self._pose_generation
            from_descent = (edge.kind == "drop" and self._observed_ground is False
                            and self._descent_has_footing(blocks, self._foot_cell(self._input_position)[1]))
            landing_pose = self._ordinary_prediction_pose() if from_descent else None
            landing_report = self._server_grounding if from_descent else None
            landing_terrain = blocks._new_navigation_terrain_reads() if from_descent else None
            axial_pose = self._ordinary_prediction_pose() if axial_source is not None else None
            aligning = axial_source is not None and edge.kind == "walk"
            ascent_pose = self._ordinary_prediction_pose() if contact_ascent else None
            drop_pose = self._unreported_ground_pose(blocks) if supported_drop else None
            if supported_drop and (edge.kind != "drop" or departure is None or drop_pose is None):
                return "edge_unavailable"
            witnessed = contact is not None or from_descent or axial_source is not None or contact_ascent or supported_drop
            clipped_to_floor = False
            predicted = None
            submitted_position = None
            correction = self._last_correction_tick
            observed_sequence = self._position_sequence
            sent = indeterminate = completed = False
            neutral_sent = uncertain_jump = False
            axial_landing = None
            launch_sequence = self._position_sequence
            jump_submitted = False
            corrected_release = None
            recovery_position = None
            recovery_clipped = recovery_neutral = False
            floor = min(self._input_position[1] - 1.62, edge.frames[-1][1].feet_position[1])
            # Keep the takeoff and landing floors in bounds when refreshing at the apex.
            terrain_origin = edge.frames[0][1]._terrain.origin
            reserved = edge.stop_frames + 2
            if remaining < reserved or deadline is not None and loop.time() + reserved * .05 > deadline:
                return outcome("budget")

            def pose_current():
                return (generation == self._pose_generation and self._input_position is not None
                        and self._teleport_pending is None and can_release_input())

            def observed_since_prediction():
                return (self._last_correction_tick != correction or self._position_sequence != observed_sequence)

            def prediction_pose_current():
                # The launch contact is no longer underfoot in the air. Its pose still owns the prediction.
                if contact_ascent and (self._ordinary_prediction_pose() != ascent_pose
                        or self._position_sequence == self._external_motion_position_sequence):
                    return False
                if axial_source is not None:
                    if (self._ordinary_prediction_pose() != axial_pose
                            or self._position_sequence == self._external_motion_position_sequence):
                        return False
                if corrected_release is not None:
                    report, observation, pose, reads = corrected_release
                    return (self._server_grounding is report and self.position_observation is observation
                            and self._observed_ground is False and self._position_sequence == observation.sequence
                            and self._position_sequence != self._external_motion_position_sequence
                            and self._unconfirmed_ground_release_tick is None
                            and self._dry_prediction_pose(self._ordinary_prediction_pose()) == pose
                            and blocks._navigation_terrain_current(reads))
                if supported_drop:
                    return self._unreported_ground_pose(blocks) == drop_pose
                if from_descent:
                    return self._ordinary_prediction_pose() == landing_pose
                return contact is None or self._ordinary_prediction_pose() == contact.pose

            def current_pose():
                if (not pose_current() or not prediction_pose_current() or indeterminate
                        or supported_drop and predicted is not None and self._input_position is not submitted_position
                        or corrected_release is not None and self._input_position is not recovery_position):
                    return None
                if predicted is None:
                    start = (departure() if departure is not None else
                             self._navigation_ordinary_start(blocks, idle_contact=contact is not None))
                    if not isinstance(start, tuple):
                        return None
                    grounded = True
                else:
                    grounded = self._observed_ground if observed_since_prediction() else predicted.on_ground
                if grounded is None:
                    return None
                x, eye_y, z = self._input_position
                vx, vy, vz = self._velocity
                reads = corrected_release[3] if corrected_release is not None else landing_terrain
                with blocks._track_navigation_terrain(reads) if reads is not None else nullcontext():
                    return _capture_pose(blocks, (x, eye_y - 1.62, z), (.6, 1.8), self._rotation[1],
                                         ordinary=True, on_ground=grounded, terrain_origin=terrain_origin,
                                         velocity=(vx, 0.0 if grounded else vy, vz))

            def matches(expected, actual):
                return (isinstance(actual, PlayerSimulationState) and actual.on_ground == expected.on_ground
                        and math.dist(actual.feet_position, expected.feet_position) <= _POSE_TOLERANCE
                        and math.dist(actual.velocity, expected.velocity) <= _POSE_TOLERANCE)

            def coast_from(state):
                return (_ordinary_coast(state, floor) if axial_source is None
                        else _axial_drop_coast(state, axial_source, landing, upper_only=aligning))

            def approach_current(control):
                return (axial_source is None or not (control.forward or control.strafe)
                        or (blocks._descent_landing(_runout(axial_source, landing), runout=True) is True
                            and graph.edge(axial_source, landing, allow_ordinary=False, check_descent_source=False) is True))

            def record_axial_contact(current):
                if (axial_landing is None or not neutral_sent or not isinstance(current, PlayerSimulationState)
                        or not current.on_ground or current.velocity != (0., 0., 0.)
                        or self._input_position is not submitted_position or not prediction_pose_current()):
                    return
                tick, report = axial_landing
                if report is None or report[1] or self._server_grounding is not report:
                    return
                runout = _runout(axial_source, landing)
                target = (tick, landing[1], frozenset((landing[::2], runout[::2])))
                receipt = _PredictedDescent(target, axial_source[::2], blocks, dimension, axial_pose,
                                            correction=report, position=submitted_position)
                if receipt.landed and receipt.supports(submitted_position):
                    self._predicted_descent = receipt
                    self._fall_velocity = None

            def proves_contact_hop(start, frames):
                if not isinstance(start, PlayerSimulationState) or not start.on_ground:
                    return False
                if contact is not None:
                    if (not self._idle_contact_current(contact)
                            or self._input_position is not (contact.position if predicted is None else submitted_position)):
                        return False
                elif supported_ascent:
                    # Launch immediately from a fresh witness; never authorize a
                    # later jump from an unreported moving pose.
                    if predicted is not None or departure is None or departure() is None:
                        return False
                elif (not contact_ascent or not prediction_pose_current()
                        or self._observed_ground is not True
                        or (predicted is not None and self._input_position is not submitted_position)):
                    return False
                for controls, expected in frames:
                    start = _simulate_dry_step(start, controls)
                    if not matches(expected, start):
                        return False
                return (start.on_ground and max(map(abs, start.velocity)) < _REST_SPEED
                        and blocks._level_walk_clearance(start.feet_position, start.feet_position) is True)

            def recheck_ordinary_frame(before, control, expected):
                current = _capture_pose(blocks, before.feet_position, (.6, 1.8), before.yaw, ordinary=True,
                                        on_ground=before.on_ground, velocity=before.velocity,
                                        terrain_origin=terrain_origin)
                if not matches(before, current):
                    return False
                step = _simulate_dry_step(current, control)
                return matches(expected, step) and isinstance(coast_from(step), tuple)

            async def submit(control, state, *, releasing=False, before=None, launch_frames=()):
                nonlocal remaining, submitted, release_input, predicted, correction, observed_sequence
                nonlocal sent, indeterminate, neutral_sent, uncertain_jump, use_ground_velocity, submitted_position
                nonlocal release_ground_step, release_walk_height, clipped_to_floor, axial_landing
                nonlocal jump_submitted, recovery_position, recovery_clipped, recovery_neutral
                if control.yaw is not None:
                    self._set_facing(0., control.yaw)
                tick = self._tick
                correction = self._last_correction_tick
                observed_sequence = self._position_sequence
                send = self._send_input if releasing else send_input
                transport_tick = None
                revision = blocks._navigation_revision
                origin, motion = self._input_position, self._velocity

                def mark_ordinary_submission(tick):
                    nonlocal transport_tick, revision
                    if (not pose_current() or not prediction_pose_current() or observed_since_prediction()
                            or not self._standard_ground_motion(blocks)
                            or supported_ascent and (self._input_position is not origin or self._velocity != motion)
                            or corrected_release is not None and (
                                not releasing or control.jump or control.forward or control.strafe
                                or self._input_position is not origin or self._velocity != motion
                                or origin is not recovery_position)
                            or supported_drop and (
                                (self._stop_requested or expired()) and not releasing
                                or (departure() is None if predicted is None
                                    else self._input_position is not submitted_position))
                            or axial_source is not None and (control.forward or control.strafe)
                            and (self._stop_requested or expired())
                            or launch_frames and (self._stop_requested or expired()
                                                  or contact is not None and not self._idle_contact_current(contact)
                                                  or contact is None and not supported_ascent
                                                  and self._observed_ground is not True
                                                  or supported_ascent and (not control.jump or departure() is None))):
                        raise _StraightWalkUnsafe
                    if revision != blocks._navigation_revision:
                        if (not approach_current(control) or not recheck_ordinary_frame(before, control, state)
                                or launch_frames and not proves_contact_hop(current_pose(), launch_frames)):
                            raise _StraightWalkUnsafe
                        revision = blocks._navigation_revision
                    transport_tick = tick

                try:
                    hook = {"on_transport_send": mark_ordinary_submission} if witnessed else {}
                    await send(
                        False, move_vector=(control.strafe, control.forward), jump_pressed=control.jump,
                        ordinary_step=state, **hook,
                    )
                except _StraightWalkUnsafe:
                    if not witnessed or transport_tick is not None:
                        raise
                    return False
                except (Exception, asyncio.CancelledError):
                    indeterminate = transport_tick is not None if witnessed else tick != self._tick
                    uncertain_jump = indeterminate and control.jump
                    raise
                finally:
                    if transport_tick is not None or (not witnessed and tick != self._tick):
                        remaining -= 1
                        moving = bool(control.forward or control.strafe or control.jump)
                        submitted += moving
                        neutral_sent = not moving
                        sent = use_ground_velocity = True
                        # All releases from this transition belong to this action.
                        release_input = False
                        release_ground_step = release_walk_height = None
                if (not prediction_pose_current()
                        or (witnessed and revision != blocks._navigation_revision
                            and not observed_since_prediction() and not recheck_ordinary_frame(before, control, state))):
                    indeterminate = True
                    uncertain_jump = control.jump
                    return False
                predicted = state
                submitted_position = self._input_position
                if control.jump:
                    jump_submitted = True
                if corrected_release is not None:
                    if (transport_tick is None or observed_since_prediction()
                            or self._input_position != (state.feet_position[0], state.feet_position[1] + 1.62,
                                                        state.feet_position[2])
                            or self._velocity != state.velocity):
                        indeterminate = True
                        return False
                    recovery_position = self._input_position
                    if recovery_clipped:
                        recovery_neutral = True
                    elif (not before.on_ground and state.on_ground
                          and state.feet_position[1] < before.feet_position[1]):
                        recovery_clipped = True
                if ((from_descent or axial_source is not None)
                        and transport_tick is not None and not observed_since_prediction()
                        and not before.on_ground and state.on_ground and state.feet_position[1] < before.feet_position[1]):
                    clipped_to_floor = True
                    if axial_source is not None:
                        axial_landing = tick, self._server_grounding
                return True

            def remember_corrected_contact(current):
                if (corrected_release is None or not recovery_clipped or not recovery_neutral
                        or not isinstance(current, PlayerSimulationState) or not current.on_ground
                        or current.velocity != (0., 0., 0.) or self._velocity != current.velocity
                        or self._input_position is not recovery_position or interrupted() is not None
                        or not prediction_pose_current()):
                    return
                x, y, z = current.feet_position
                cells = _walking_footprint(self._foot_cell(recovery_position)[1], x, z)
                reads = corrected_release[3]
                with blocks._track_navigation_terrain(reads):
                    # A corrected hop can coast onto a narrow edge rather than
                    # its target. Only keep this local contact when a real dry
                    # supporting column has a proved ordinary centering path.
                    if (blocks._level_walk_clearance(current.feet_position, current.feet_position) is not True
                            or not any(_dry_cruise_stance(blocks, cell)
                                       and isinstance(self._navigation_entry_path(blocks, recovery_position, cell), tuple)
                                       for cell in cells)):
                        return
                if prediction_pose_current():
                    self._remember_idle_contact(blocks, recovery_position, self._ordinary_prediction_pose(),
                                                full_footprint=False)

            async def settle():
                nonlocal remaining, witnessed, corrected_release, recovery_position
                report = self._server_grounding
                observation = self.position_observation
                pose = self._dry_prediction_pose(self._ordinary_prediction_pose())
                if (result == "position_changed" and edge.kind == "jump" and jump_submitted and not witnessed
                        and ordinary_land and not legacy and follow_wake is None and near_anchor is None
                        and active_plan is not None and not (active_plan.edits or active_plan.passages
                                                             or proof_handoffs or terrain_prefix
                                                             or opened_passages or pressure_passages)
                        and self._observed_ground is False and observation is not None
                        and observation.source == "CorrectPlayerMovePrediction"
                        and observation.sequence == self._position_sequence > launch_sequence
                        and self._position_sequence != self._external_motion_position_sequence
                        and report is not None and not report[1] and report[2] is self.position is self._input_position
                        and report[3] == self._velocity and pose is not None
                        and self._unconfirmed_ground_release_tick is None and interrupted() is None):
                    # The prior hop failed, but this is a new real own pose
                    # and velocity. Track its neutral release independently.
                    corrected_release = report, observation, pose, blocks._new_navigation_terrain_reads()
                    recovery_position = self._input_position
                    witnessed = True
                while remaining > 1 and pose_current() and self._standard_ground_motion(blocks):
                    current = current_pose()
                    if not isinstance(current, PlayerSimulationState):
                        break
                    coast = coast_from(current)
                    if not isinstance(coast, tuple):
                        break
                    if not coast:
                        if not neutral_sent or corrected_release is not None and recovery_clipped and not recovery_neutral:
                            if supported_drop or corrected_release is not None:
                                if not await submit(PlayerSimulationControls(), current, releasing=True, before=current):
                                    break
                            else:
                                await self._send_input(False, ordinary_step=current)
                                remaining -= 1
                                if not prediction_pose_current():
                                    break
                        remember_corrected_contact(current_pose())
                        return True
                    controls, frame = coast[0]
                    if not await submit(controls, frame, releasing=True, before=current):
                        break
                    await asyncio.sleep(.05)
                if pose_current():
                    self._unconfirmed_ground_release_tick = self._tick
                    self._unpredicted_release_tick = self._tick
                    # The reserved frame could have delivered a raw jump press.
                    self._jump_was_pressed |= uncertain_jump
                    await self._send_input(False, hold_position=True)
                    remaining -= 1
                return False

            result = "edge_unavailable"
            settled = True
            unwinding = False
            try:
                for index, (controls, expected) in enumerate(edge.frames):
                    if (stop := interrupted()) is not None:
                        result = stop
                        break
                    if not self._standard_ground_motion(blocks):
                        break
                    current = current_pose()
                    if not isinstance(current, PlayerSimulationState):
                        break
                    if predicted is not None and not matches(predicted, current):
                        result = "position_changed"
                        break
                    step = _simulate_dry_step(current, controls)
                    if (not approach_current(controls) or not matches(expected, step)
                            or not isinstance(coast_from(step), tuple)):
                        break
                    launch_frames = ()
                    if (contact is not None or contact_ascent) and (predicted is None or controls.jump):
                        launch_frames = edge.frames[index:]
                        if not proves_contact_hop(current, launch_frames):
                            break
                    if not await submit(controls, step, before=current, launch_frames=launch_frames):
                        break
                    await asyncio.sleep(.05)
                else:
                    current = current_pose()
                    if (matches(predicted, current) and (contact is None and not contact_ascent or (current.on_ground
                            and max(map(abs, current.velocity)) < _REST_SPEED
                            and blocks._level_walk_clearance(current.feet_position, current.feet_position) is True))):
                        accepted_level = axial_source[1] if aligning else landing[1]
                        completed = True
                        if contact is not None and self._input_position is submitted_position:
                            self._transfer_idle_contact(contact, submitted_position)
                        elif from_descent and (stop := interrupted()) is not None:
                            completed, result = False, stop
                        elif (from_descent and clipped_to_floor and current.on_ground and neutral_sent
                              and current.velocity == (0., 0., 0.) and self._server_grounding is landing_report
                              and blocks._navigation_terrain_current(landing_terrain)):
                            self._remember_idle_contact(blocks, submitted_position, landing_pose, full_footprint=True)
                    else:
                        result = "position_changed"
            except (Exception, asyncio.CancelledError):
                unwinding = True
                raise
            finally:
                if not completed and sent and self._idle_fall_contact is contact:
                    self._idle_fall_contact = None
                if sent and not completed:
                    try:
                        settled = await settle()
                    except (Exception, asyncio.CancelledError):
                        if not unwinding:
                            raise
            if completed:
                if axial_source is not None and interrupted() is None:
                    record_axial_contact(current_pose())
                return None
            if sent and not settled:
                if isinstance(result, NavigationResult):
                    return replace(result, reason=result.reason or "input_release_unconfirmed")
                invalidate("input_release_unconfirmed")
                return outcome("unknown", reason="input_release_unconfirmed")
            if sent and pose_current():
                if axial_source is not None and interrupted() is None:
                    record_axial_contact(current_pose())
                accepted_level = self._foot_cell(self._input_position)[1]
            return result

        # A held sneak release must still be sent after the action deadline.
        async with release_on_exit(sneak_changed=True):
            try:
                async with timeout, release_on_exit(), watch_flat_route(), watch_passages():
                    while True:
                        if opened_passages:
                            finish_passage_restorations()
                        resuming = parked
                        if parked:
                            # Recheck the latest state before sleeping, including updates during input release.
                            follow_wake.clear()
                            status = parked_status()
                            if status is None:
                                await follow_wake.wait()
                                continue
                            if isinstance(status, NavigationResult):
                                return status
                            parked = False
                            follow_wait = None
                            aimed_cell = None
                            invalidate(status)

                        result = interrupted()
                        if result is not None:
                            return result
                        passage_arrival = None
                        if not passage_motion_released():
                            if not await wait_passage_frame():
                                return outcome("budget")
                            continue
                        if pressure_passages:
                            pressure_progress()
                        if opened_passages:
                            for lease in tuple(opened_passages.values()):
                                if lease.restoring or passage_unchanged(lease):
                                    continue
                                if not lease.observation.opening_still_known():
                                    unrestored_passage = "passage_external_change"
                                    passage_hold = release_input = True
                                    return outcome("unknown")
                                relinquish_passage(lease)
                                invalidate("passage_external_change", preserve_cruise=True)
                            passage_crossings()
                        x, y, z = self._input_position
                        current = self._foot_cell(self._input_position)
                        current_y = current[1]
                        if route:
                            deferred_shared_passages.intersection_update((*route, current))
                        if current in shared_passages and shared_passage_closed(current):
                            if not await wait_passage_frame():
                                return outcome("budget")
                            continue
                        if parkour_ground_cells and (current not in parkour_ground_cells
                                or parkour_pose_stamp() != parkour_landing_stamp
                                or self._teleport_pending is not None):
                            return abandon("unknown", "position_changed")
                        if water_footing is not None:
                            generation, sequence, _ = water_footing
                            correction = self._server_grounding
                            if (self._pose_generation != generation or self._teleport_pending is not None
                                    or sequence == self._external_motion_position_sequence):
                                return abandon("unknown", "position_changed")
                            if self._position_sequence != sequence:
                                if (correction is None or not correction[1] or correction[2] is not self.position
                                        or not self._at_standing_height(current_y)):
                                    return abandon("unknown", "position_changed")
                                water_footing = None
                            elif not water_has_footing(current_y):
                                return abandon("unknown", "edge_unavailable")
                        if edge_entry is not None:
                            destination = route[0]
                            ty = destination[1]
                            shore = shore_entry is not None
                            if shore and self._navigation_shore_pose(blocks, ty) != shore_entry:
                                return abandon("unknown", "position_changed")
                            if (not self._navigation_edge_pose(ty, blocks)
                                    or any(current[i] not in (anchor[i], destination[i]) for i in (0, 2))):
                                invalidate("position_changed")
                                continue
                            tx, _, tz = edge_entry[0]
                            feet = (x, y - 1.62, z)
                            waypoint = (tx, feet[1], tz)
                            wet_footprint = shore and blocks._overhangs_water(feet)
                            if (blocks._flat_stance(destination, allow_vegetation=True) is not True
                                    or blocks._level_walk_clearance(feet, waypoint, shore=wet_footprint) is not True):
                                invalidate("edge_unavailable")
                                continue
                            intermediate = len(edge_entry) > 1
                            if (not intermediate and reached_cell(destination, x, z)
                                    and self._teleport_pending is None):
                                anchor = destination
                                edge_entry = None
                                shore_entry = None
                            else:
                                if intermediate:
                                    nx, _, nz = edge_entry[1]
                                    following = (nx, feet[1], nz)
                                    if blocks._level_walk_clearance(waypoint, following,
                                                                   shore=shore and blocks._overhangs_water(waypoint)) is not True:
                                        invalidate("edge_unavailable")
                                        continue
                                    if (math.hypot(tx - x, tz - z) <= .12 and horizontal_speed() < _REST_SPEED
                                            and blocks._level_walk_clearance(feet, following, shore=wet_footprint) is True):
                                        edge_entry.popleft()
                                        continue
                                if remaining <= 0:
                                    return outcome("budget")
                                ice = shore and _dry_ice_stance(blocks, current)
                                # A forward tap after braking or turning can
                                # activate stock sprint without a sprint flag.
                                directions = ground_directions(tx - x, tz - z, ice=ice, sideways=shore)
                                if directions is None:
                                    return abandon("unreachable", "edge_unavailable")
                                if shore and directions[1] >= _SPRINT_FORWARD_THRESHOLD:
                                    return abandon("unknown", "edge_unavailable")
                                stay_in = (anchor if intermediate and self._foot_cell((tx, y, tz)) == anchor else None)
                                coast = partial(check_entry_coast, shore=shore_entry) if shore else check_entry_coast
                                frame_tick = self._tick
                                try:
                                    await send_ground_frame(directions, {"ice_cruise": True} if ice else {},
                                                            partial(coast, stay_in=stay_in), None)
                                except _StraightWalkUnsafe:
                                    return abandon("unknown", "edge_unavailable")
                                finally:
                                    # A reserved frame may reach the transport before cancellation unwinds the send.
                                    if self._tick != frame_tick:
                                        release_input = True
                                        release_walk_height = None
                                        release_ground_step = coast
                                        if shore:
                                            release_ice_cruise = ice
                                submitted += int(max(map(abs, directions)) > .01)
                                remaining -= 1
                                await asyncio.sleep(.05)
                                continue
                        if water_runout is not None and current not in water_runout[2]:
                            water_runout = None
                        carpet_footing = carpet_has_footing(current)
                        carpet_overlap = (self._carpet_overlap(graph, current, predicted=carpet_footing)
                                          if not route or anchor == route[0] else None)
                        if self._observed_ground is True:
                            ladder_deck = None
                        deck_walk = ladder_has_footing(self._input_position)
                        descent_walk = ordinary_land and self._descent_has_footing(blocks, current_y)
                        water_walk = water_footing is not None and self._observed_ground is not True
                        if (route and release_walk_height is not None and release_walk_height is path_walk_height
                                and self._observed_ground is None and remaining > 0 and recoverable_sprint()
                                and any(tick == self._observed_sprint_speed_at[0] and plan is active_plan
                                        and pose == self._unreported_ground_pose(blocks) and not neutral
                                        for tick, plan, pose, neutral in path_frames)):
                            if await finish_walk_segment():
                                continue
                            try:
                                await release_sprint(None, {}, path_walk=path_walk_height)
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            continue
                        mixed_footing = False
                        if route and last_cruise_corridor is not None and release_walk_height is not None:
                            try:
                                mixed_footing = abs(y - release_walk_height(x, z)) <= .001
                            except _StraightWalkUnsafe:
                                if remaining > 0 and recoverable_sprint():
                                    if await finish_walk_segment():
                                        continue
                                    try:
                                        await release_sprint(last_cruise_corridor, {}, mixed_surface=True)
                                    except _StraightWalkUnsafe:
                                        return abandon("unknown", "edge_unavailable")
                                    continue
                        # Position-only updates cannot turn an airborne correction into a stance.
                        tread_standing = False
                        offset_tread = self._navigation_offset_tread(graph, current)
                        traversal_standing = self._navigation_traversal_pose(graph, current)
                        if parkour_ground_cells:
                            # A compatible old airborne correction remains a server observation.
                            # The committed contact and coast permit supported movement from this pose.
                            try:
                                check_parkour_ground_step(self._input_position, self._input_position)
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "stance_unavailable")
                            standing = True
                        elif (deck_walk or descent_walk or water_walk or mixed_footing or path_has_footing(current_y)
                              or carpet_footing):
                            standing = True
                        elif route and carpet_leg(anchor, route[0]):
                            try:
                                floor_y = carpet_height(carpet_overlap or (anchor, route[0]), x, z)
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            standing = abs(y - floor_y) <= .001
                        elif graph.carpet_walking and blocks._walking_carpet(current) and self._observed_ground is True:
                            standing = self._at_standing_height(current_y + 1 / 16, tolerance=.001)
                        elif graph.tread_kind(current) is not None or offset_tread or traversal_standing:
                            with blocks._track_missing_sections() if local_windows and not submitted and route is None else nullcontext(()) as missing_stance:
                                footing = tread_contact(traversal=traversal_standing)
                            if footing is None:
                                if missing_stance:
                                    pose = self._pose_generation, self._position_sequence, self._input_position

                                    def current_stance():
                                        return (interrupted() is None and self._ray_pose_current
                                                and pose == (self._pose_generation, self._position_sequence,
                                                             self._input_position))

                                    refreshed = await self._refresh_navigation_stance_terrain(
                                        blocks, missing_stance, refreshed_stance_sections, current_stance,
                                    )
                                    if (result := interrupted()) is not None:
                                        return result
                                    if refreshed:
                                        continue
                                return abandon("unknown", "stance_unavailable")
                            standing = footing is not False
                            tread_standing = standing and not offset_tread
                        else:
                            standing = (self._idle_contact_at(blocks, current_y) is not None
                                        or carpet_overlap is not None
                                        or self._walking_height(blocks, current, grass_path_walking))
                        # A recognized stock sprint burst can arrive during a lowered turn and
                        # temporarily fail the walking-height guard despite matching the support.
                        if (not standing and route and corner_corridor is not None
                                and current in corner_corridor and current_y == accepted_level
                                and graph.in_bounds(current) and lowered_path_plane(current_y, y)
                                and self._observed_ground is True and self._teleport_pending is None
                                and remaining > 0 and recoverable_sprint()
                                and blocks._dry_grass_path_stance(current) is True):
                            if await finish_walk_segment():
                                continue
                            try:
                                await release_sprint(corner_corridor, {})
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            continue
                        in_bounds = graph.in_bounds(current)
                        if (not standing and route and not airborne_walk_recovery and ordinary_land
                                and not legacy and near_anchor is None and follow_wake is None
                                and release_input and submitted > 0 and remaining > 0
                                and active_plan is not None and not (active_plan.edits or active_plan.passages)
                                and not (opened_passages or pressure_passages or sprint_start is not None
                                         or ladder_deck is not None or water_footing is not None
                                         or parkour_ground_cells or release_walk_height is not None
                                         or edge_entry is not None or self._jump_floor_y is not None
                                         or self._jump_was_pressed)
                                and anchor[1] == route[0][1] == accepted_level
                                and _block_column(x, z) in {_block_column(anchor[0], anchor[2]),
                                                           _block_column(route[0][0], route[0][2])}
                                and self._observed_ground is False and self._teleport_pending is None
                                and self._position_sequence != self._external_motion_position_sequence
                                and self._standard_ground_motion(blocks)
                                and _fresh_walk_correction(self.position_observation, self._input_position,
                                                           route_observation_sequence, (), current,
                                                           remaining=remaining, expired=expired(),
                                                           stopped=self._stop_requested)):
                            correction = self._server_grounding
                            pose = self._ordinary_prediction_pose()
                            if (pose is not None and correction is not None and not correction[1]
                                    and correction[2] is self._input_position
                                    and all(map(math.isfinite, (*correction[2], *correction[3])))
                                    and correction[3][1] > 0 and .05 < y - (accepted_level + 1.62) <= 1.25):
                                # The current supported plane is no longer a standing pose.
                                # Retain the server's correction and only resume on real contact.
                                airborne_walk_recovery = True
                                recovery_generation = self._pose_generation
                                columns = {(anchor[0], anchor[2]), (route[0][0], route[0][2])}

                                def recovery_current():
                                    return (not expired() and not self._stop_requested and not self._closing
                                            and not self._server_disconnected and can_release_input()
                                            and self._teleport_pending is None
                                            and self._pose_generation == recovery_generation
                                            and self._ordinary_prediction_pose() == pose
                                            and self._position_sequence != self._external_motion_position_sequence
                                            and self._standard_ground_motion(blocks))

                                def recovery_landing(cell):
                                    if ((cell[0], cell[2]) in columns and abs(cell[1] - accepted_level) <= 1
                                            and graph.in_bounds(cell)
                                            and self._navigation_start_status(graph, cell) is None
                                            and blocks._flat_stance(cell, allow_vegetation=True) is True):
                                        return cell
                                    return None

                                def recovery_frame():
                                    nonlocal remaining, release_input
                                    remaining -= 1
                                    release_input = False

                                await finish_walk_segment()
                                landed = await self._settle_unexpected_walk_correction(
                                    blocks, frames=min(20, remaining), current=recovery_current,
                                    landing=recovery_landing, on_frame=recovery_frame,
                                )
                                if landed is None:
                                    if (result := interrupted()) is not None:
                                        return result
                                    return abandon("unknown", "position_changed")
                                accepted_level = landed[1]
                                release_ground_step = release_walk_height = None
                                release_direct_coast = False
                                rolling = False
                                aimed_cell = None
                                ground_contact_pose = ground_contact_position = None
                                invalidate("position_changed")
                                continue
                        if not standing or not in_bounds:
                            uncertain = ladder_deck is not None or (follow_wake is not None and not in_bounds)
                            return abandon("unknown" if uncertain else "unreachable", "position_changed")
                        if self._teleport_pending is not None or resuming:
                            accepted_level = current_y
                            use_ground_velocity |= current_y > start[1]
                        elif current_y != accepted_level:
                            return abandon("unreachable", "position_changed")

                        if walk_slot_ns is not None and not continues_paced_walk(current, x, z, deck_walk):
                            if await finish_walk_segment():
                                continue
                        requested_goal = goal if preferred_goal is None else preferred_goal
                        if follow_wake is not None:
                            current_goal = resolve_search_goal(requested_goal)
                        elif near_anchor is None:
                            current_goal = self._navigation_goal(blocks, requested_goal, instances,
                                                                  visibility_budget=visibility_budget)
                        else:
                            current_goal = _StandingNearState(requested_goal, point=near_anchor(),
                                                              clearance=near_clearance)
                        if window_origins is not None and (anchors := current_goal.moving_anchors()) != moving_anchors:
                            if terrain_prefix:
                                invalidate("goal_unmatched", preserve_cruise=True)
                            moving_anchors = anchors
                            window_origins.clear()
                            window_origins.add(graph.origin)
                        target = current_goal.block_exists if legacy else True
                        if tread_standing:
                            stance, edge_pose = True, False
                        elif route is None:
                            stance, edge_pose = self._navigation_walk_stance(graph, current)
                        else:
                            stance, edge_pose = graph.walk_stance(current), False
                        status = stance_failure(stance, target)
                        settled = horizontal_speed() < _REST_SPEED if edge_pose else reached_cell(current, x, z)
                        if (inherited_sprint and ordinary_land and not legacy and route is None and remaining > 0
                                and self._observed_sprint_speed_at is not None
                                and (speed_stance := self._navigation_speed_stance(blocks)) is not None):
                            at_goal = graph.check_goal(
                                current_goal, current, eye=(x, y, z), visibility_standing=visibility_standing,
                                edge_pose=edge_pose,
                            )[0]
                            if at_goal is False or (at_goal is True and not settled):
                                reset = await self._request_navigation_ground_speed(
                                    blocks, speed_stance, deadline, current=speed_start_current,
                                )
                                if reset is not None:
                                    return outcome(reset)
                                remaining -= 1
                                origin = graph.origin
                                graph = self._navigation_graph(blocks, start, rules, ordinary_land=ordinary_land)
                                graph.origin = origin
                                graph.shared_passages = shared_passages
                                calibrated = graph.allow_gap
                                inherited_sprint = False
                                continue
                        if budget_arrival and (status is not None or not (self._observed_ground is True or descent_walk)
                                               or not dry_cruise_stance(current)
                                               or not self._standard_ground_motion(blocks)):
                            return outcome("budget")
                        if status is not None:
                            if legacy or status == "unreachable":
                                return abandon(status, "stance_unavailable")
                            invalidate("stance_unavailable")
                        elif current == aimed_cell and settled and self._teleport_pending is None:
                            if passage_pause:
                                await restore_passages()
                                # An exit can also be the endpoint of the current search window.
                                if active_plan is None or active_plan.endpoint != current:
                                    active_plan = aimed_cell = None
                                passage_pause = False
                                if self._server_disconnected and unrestored_passage is not None:
                                    return outcome("unknown")
                                if (result := interrupted()) is not None:
                                    return result
                                continue
                            if planned_passage is not None:
                                if remaining <= 0:
                                    return outcome("budget")
                                pair = planned_passage.stance, planned_passage.position
                                if pair in rules.pressure_passages:
                                    result = await execute_pressure_passage(planned_passage)
                                else:
                                    state = _read_passage(blocks, planned_passage.position)
                                    if state is not None and state.opened and planned_passage.position not in opened_passages:
                                        invalidate("edge_unavailable")
                                        continue
                                    result = await execute_passage(planned_passage)
                                if self._server_disconnected and unrestored_passage is not None:
                                    return outcome("unknown")
                                if (status := interrupted(check_deadline=False)) is not None:
                                    return status
                                if result != "confirmed":
                                    if result == "retry":
                                        invalidate("passage_external_change")
                                        continue
                                    if result == "player_blocked":
                                        if not await wait_passage_frame():
                                            return outcome("budget")
                                        continue
                                    if result == "rejected":
                                        return outcome("rejected", reason="passage_permission")
                                    if result == "busy":
                                        return outcome("unknown", reason="passage_click_pending")
                                    if result == "budget":
                                        return outcome("budget")
                                    return outcome("unknown", reason=unrestored_passage or "passage_open_unavailable")
                                planned_passage = active_plan = aimed_cell = None
                                continue
                            if planned_edit is not None:
                                if remaining < (2 if planned_edit.kind == "dig" else 1):
                                    return outcome("budget")
                                result = await execute_edit(planned_edit)
                                if isinstance(result, NavigationResult):
                                    return result
                                if replacement_plan is not None or edit_proof_stale:
                                    edit_proof_stale = False
                                    aimed_cell = None
                                    invalidate("edge_unavailable")
                                    continue
                                if result != "confirmed":
                                    return outcome(result)
                                digs += int(planned_edit.kind == "dig")
                                placements += int(planned_edit.kind == "place")
                                if emit_event is not None:
                                    emit_event(NavigationEvent("transition_completed", original_goal, plan=active_plan))
                                edit_submitted = False
                                confirmed_window_edit |= bool(proof_handoffs)
                                resume_handoffs = proof_handoffs
                                planned_edit = active_plan = aimed_cell = None
                                continue
                            if follow_approach is not None and active_plan is not None and current == active_plan.endpoint:
                                if opened_passages:
                                    await restore_passages(finishing=True)
                                    if unrestored_passage is not None:
                                        return outcome("unknown")
                                if (result := await park_outside(follow_approach, current)) is not None:
                                    return result
                                follow_approach = None
                                continue
                            if active_plan is not None and active_plan.status == "partial":
                                if terrain_prefix or partial_advances(current_goal, current):
                                    if proof_handoffs:
                                        if not handoff_open(proof_handoffs[0]):
                                            invalidate("edge_unavailable")
                                            continue
                                        resume_handoffs = proof_handoffs[1:]
                                    if graph.allow_water:
                                        approach = verified_flat_approach(current, self.position,
                                                                          carried=water_window_approach)
                                        origin = (flat_walk_origin if water_window_approach is None
                                                  else water_window_approach[0])
                                        water_window_approach = (origin, approach) if approach else None
                                    window_origins.add(current)
                                    graph.origin = current
                                    active_plan = aimed_cell = None
                                    terrain_prefix = False
                                else:
                                    invalidate("goal_unmatched")
                            else:
                                matches, faces = graph.check_goal(current_goal, current, eye=(x, y, z),
                                                                  visibility_standing=visibility_standing,
                                                                  edge_pose=edge_pose)
                                if matches is True:
                                    if (unrestored_passage is None
                                            and any(watch.pending_click is None for watch in pressure_passages.values())):
                                        passage_arrival = (current, faces, self._input_position,
                                                           blocks._navigation_revision, passage_target_points())
                                        await settle_pressure_passages()
                                        if (result := interrupted()) is not None:
                                            return result
                                        if unrestored_passage is None:
                                            continue
                                    if opened_passages:
                                        await restore_passages(finishing=True)
                                        if self._server_disconnected and unrestored_passage is not None:
                                            return outcome("unknown", current, faces)
                                        if (result := interrupted()) is not None:
                                            return result
                                        if not passage_stance(current, self._input_position):
                                            return abandon("unknown", "stance_unavailable")
                                        restoring = tuple(lease for lease in opened_passages.values() if lease.restoring)
                                        if restoring:
                                            passage_arrival = (current, faces, self._input_position,
                                                               blocks._navigation_revision, passage_target_points())
                                            await wait_passages(restoring)
                                            continue
                                    if unrestored_passage is not None:
                                        return outcome("rejected" if unrestored_passage == "passage_restore_permission" else "unknown",
                                                       current, faces)
                                    if follow_wake is not None:
                                        if window_origins is not None:
                                            window_origins.clear()
                                            window_origins.add(current)
                                            graph.origin = current
                                        parked = True
                                        continue
                                    point = _aim_point(faces)
                                    if point is not None:
                                        await self.look_at(point)
                                    return outcome("reached", current, faces)
                                if route is None:
                                    invalidate("goal_unmatched")
                        elif route is None and active_plan is not None:
                            # The pose changed after the tentative arrival and input release.
                            invalidate("position_changed")

                        if (follow_wake is not None and route is not None
                                and self._ground_correction_tick == self._tick - 1
                                and self._input_position is self.position and self._teleport_pending is None
                                and at_center(current, x, z) and horizontal_speed() < _REST_SPEED
                                and current_goal.check(current, eye=(x, y, z))[0] is True):
                            # The latest sent frame was corrected to an in-range stance on this leg.
                            await release_at_arrival(current)
                            continue

                        if budget_arrival:
                            return outcome("budget")

                        if route is not None:
                            next_cell = route[0]
                            # Corrections can place the player outside the current leg.
                            off_axis = (abs(x - (anchor[0] + 0.5)) if anchor[0] == next_cell[0]
                                        else abs(z - (anchor[2] + 0.5)))
                            if (self._teleport_pending is not None or current not in (anchor, next_cell)
                                    or (corner_corridor is None and anchor != next_cell and off_axis > 0.12)):
                                invalidate("position_changed")
                            elif (edge := walk_leg(anchor, next_cell, live_departure=current == anchor)) is not True:
                                stopped = invalidate_walk_leg(anchor, next_cell, edge, live_departure=current == anchor)
                                if stopped is not None:
                                    return stopped
                            elif flat_watch.blocked_suffix(anchor, route, walk_leg):
                                invalidate("edge_unavailable", preserve_cruise=True)
                            elif active_plan is not None and active_plan.status == "partial":
                                if follow_approach is not None and current_goal.point != follow_approach[1]:
                                    invalidate("goal_unmatched", preserve_cruise=True)
                                elif follow_approach is None and not terrain_prefix and not partial_advances(current_goal, route[-1]):
                                    invalidate("goal_unmatched")
                            elif (planned_edit is None and planned_passage is None and not passage_pause
                                  and graph.check_goal(current_goal, route[-1])[0] is not True):
                                invalidate("goal_unmatched")
                        if route is None:
                            if await finish_walk_segment():
                                continue
                            if sprint_start is not None:
                                result = await brake_sprint()
                                if result is not None:
                                    return result
                                continue
                            # An invalidation observer can synchronously request a stop.
                            if emit_event is not None and self._stop_requested:
                                return interrupted()
                            contact_entry = self._navigation_contact_entry(graph, current, current_goal, edge_pose)
                            actual_footing = contact_entry or tread_standing
                            start_eye = ((x, y, z) if actual_footing or reached_cell(current, x, z)
                                         or follow_wake is not None and horizontal_speed() < _REST_SPEED else None)
                            entry_edge = (partial(self._navigation_entry_edge, graph, (x, y, z), current,
                                                  offset_tread=offset_tread)
                                          if contact_entry else None)
                            bounds = search_rules()
                            resources = edit_resources(bounds, None) if edits_enabled else _NO_EDIT_RESOURCES
                            terrain = None
                            waiting_terrain = None

                            def accept_terrain(frontier: _TerrainFrontier):
                                nonlocal terrain, waiting_terrain
                                requestable, approach = terrain_coverage(frontier, start_confirmed=stance is True)
                                if frontier.observation_only:
                                    if not requestable:
                                        return False
                                    if frontier.clipped_observation:
                                        if (len(clipped_observation_requests) >= 4
                                                or clipped_observation_requests.intersection(frontier.sections)):
                                            return False
                                    elif side_observation_used:
                                        return False
                                if requestable:
                                    terrain = frontier
                                    return True
                                if approach and waiting_terrain is None:
                                    waiting_terrain = frontier
                                return False

                            can_observe_terrain = local_windows and (blocks._sub_chunks or any(
                                state.requestable_sections for state in blocks._coverage.values()
                            ))
                            if (replacement_plan is not None and replacement_plan[0].start == current
                                    and edit_proof_current(replacement_plan[1], current_goal, resources)):
                                plan, edit_stamp, proof_eye, proof_handoffs = replacement_plan
                            else:
                                searched = await search_live(
                                    current, current_goal, start_eye, bounds, resources, entry_edge=entry_edge,
                                    offset_tread=edge_pose and offset_tread, resume=resume_handoffs,
                                    accept_terrain=accept_terrain if can_observe_terrain else None,
                                )
                                if searched is None:
                                    replacement_plan = None
                                    continue
                                plan, edit_stamp, proof_eye, proof_handoffs = searched
                            resume_handoffs = ()
                            replacement_plan = None
                            search_expired = expired()
                            frontier = (terrain or waiting_terrain) if plan.status == "unknown" else None
                            wait_for_announcement = announced = False
                            if frontier is not None:
                                announced, wait_for_announcement = terrain_coverage(frontier, start_confirmed=stance is True)
                                if (wait_for_announcement and not announced and len(frontier.nodes) > 1
                                        and frontier.nodes[-1] not in window_origins):
                                    plan = replace(plan, status="partial", nodes=frontier.nodes, cost=frontier.cost)
                            approach = None
                            if (follow_search is not None and plan.status == follow_search[0]
                                    and plan.status in ("unknown", "unreachable", "range_limited")
                                    and follow_search[3] is not None and not (announced or wait_for_announcement)):
                                approach, plan = follow_search, follow_search[3]
                            has_route = plan.status in ("found", "partial")
                            # A delayed close can change collision while the player approaches again.
                            blocked_passages = tuple(lease for position, lease in opened_passages.items()
                                                     if lease.restoring and position in plan.nodes)
                            if blocked_passages:
                                pending = tuple(lease for lease in blocked_passages if not lease.observation.receipt.done())
                                while pending:
                                    if (result := interrupted()) is not None:
                                        return result
                                    await wait_passages(pending)
                                    pending = tuple(lease for lease in pending if not lease.observation.receipt.done())
                                continue
                            adopted = (not search_expired and has_route and (legacy or remaining >= 0)
                                       and (remaining > 0 or (start_eye is not None and len(plan.nodes) == 1)))
                            if adopted:
                                active_plan = plan
                                follow_approach = approach
                                terrain_prefix = frontier is not None and approach is None
                                deferred_shared_passages.difference_update(
                                    cell for cell in tuple(deferred_shared_passages) if cell not in plan.nodes
                                )
                            if emit_event is not None:
                                emit_event(NavigationEvent("plan", original_goal, plan=plan, adopted=adopted))
                            if search_expired:
                                return outcome("budget")
                            if self._navigation_ascent_boost(blocks) != graph.ascent_jump_boost:
                                invalidate("edge_unavailable")
                                continue
                            if preferred_goal is not None:
                                # Choose once from the synchronized pose while this action owns movement.
                                preferred_goal = None
                                if plan.status == "found":
                                    goal = requested_goal
                                elif plan.status != "budget":
                                    continue
                            if not has_route:
                                if (plan.status != "budget" and remaining > 0 and expanded < rules.max_expansions
                                        and resources.plan_inputs() != resources.plan_inputs(ignore_permissions=True)):
                                    # Attribute failure to a permission only when an otherwise viable
                                    # route requires an edit the server explicitly disallows.
                                    searched = await search_live(current, current_goal, start_eye, bounds, resources,
                                                                 entry_edge=entry_edge, offset_tread=edge_pose and offset_tread,
                                                                 ignore_permissions=True)
                                    if searched is None:
                                        continue
                                    possible, _, _, _ = searched
                                    if expired():
                                        return outcome("budget")
                                    if possible.status == "found":
                                        for edit in possible.edits:
                                            reason = resources.rejection(edit)
                                            if reason is not None:
                                                return outcome("rejected", reason=reason)
                                if frontier is not None and (announced or wait_for_announcement):
                                    if remaining <= 0 or expanded >= rules.max_expansions:
                                        return outcome("budget")
                                    if release_input or horizontal_speed() >= _REST_SPEED:
                                        await release_at_arrival(current)
                                        if remaining <= 0:
                                            return outcome("budget")
                                    pose = self._pose_generation
                                    target_points = current_goal.moving_points()
                                    checked_points = target_points
                                    match_reads = None

                                    def current_frontier():
                                        nonlocal checked_points, match_reads
                                        if interrupted() is not None:
                                            return False
                                        if (self._pose_generation != pose or self._input_position is None
                                                or self._foot_cell(self._input_position) != current
                                                or actual_footing and self._input_position != start_eye):
                                            return False
                                        if not target_points:
                                            return True
                                        latest_goal = resolve_search_goal(requested_goal)
                                        latest_points = latest_goal.moving_points()
                                        if (latest_points == checked_points and (match_reads is None
                                                or blocks._navigation_terrain_current(match_reads))):
                                            return True
                                        match_reads = blocks._new_navigation_terrain_reads()
                                        with blocks._track_navigation_terrain(match_reads):
                                            if not same_search_matches(current_goal, latest_goal, graph, current,
                                                                       start_eye, edge_pose=edge_pose):
                                                return False
                                        if frontier.exit_to is not None:
                                            metric_goal = latest_goal.terrain_goal()
                                            distance = (graph._window_metric(metric_goal, start=current)
                                                        if metric_goal is not None else None)
                                            if (distance is None or distance(frontier.exit_to)
                                                    >= min(distance(graph.origin), distance(current))):
                                                return False
                                        checked_points = latest_points
                                        return not expired()

                                    if frontier.observation_only:
                                        # At most one attempt per section per
                                        # navigation action, even across terrain
                                        # revisions. A refusal cannot spin.
                                        if frontier.clipped_observation:
                                            clipped_observation_requests.update(frontier.sections)
                                        else:
                                            side_observation_used = True
                                    if await self._observe_navigation_terrain(
                                            blocks, frontier.sections, current_frontier,
                                            await_announcement=wait_for_announcement,
                                    ):
                                        continue
                                if plan.status == "unreachable" and any(map(shared_passage_closed, deferred_shared_passages)):
                                    if (result := await wait_shared_passages()) is not None:
                                        return result
                                    continue
                                if opened_passages:
                                    await restore_passages(finishing=True)
                                    if self._server_disconnected and unrestored_passage is not None:
                                        return outcome("unknown")
                                    if (result := interrupted(check_deadline=False)) is not None:
                                        return result
                                if emit_event is not None and plan.status == "unknown":
                                    # Give a stop scheduled by the plan observer a turn before returning.
                                    await asyncio.sleep(0)
                                    if (result := interrupted()) is not None:
                                        return result
                                if (follow_search is not None and plan.status == follow_search[0]
                                        and plan.status in ("unknown", "unreachable", "range_limited")):
                                    if (result := await park_outside(follow_search, current)) is not None:
                                        return result
                                    continue
                                return outcome(plan.status)
                            # An earlier action's unresolved sprint boost can select a sprint-calibrated
                            # walking model. A route that forbids sprinting always uses the walk model,
                            # and no frame in it can resolve the boost, so waiting would deadlock.
                            if (inherited_sprint and rules.allow_sprinting
                                    and self._observed_sprint_speed_at is not None
                                    and (len(plan.nodes) > 1 or start_eye is None or plan.status == "partial")):
                                return abandon("unknown", "edge_unavailable")
                            inherited_sprint &= self._observed_sprint_speed_at is not None
                            if not legacy and remaining < 0:
                                return outcome("budget")
                            if (rolling and self._ground_correction_tick == self._tick - 1
                                    and self._input_position is self.position and self._teleport_pending is None
                                    and self._observed_ground is True and horizontal_speed() < _REST_SPEED):
                                # A fresh stationary correction supersedes the prior coast; centre the new start normally.
                                rolling = False
                            anchor = current
                            route_observation_sequence = self._position_sequence
                            walk_origin = (self.position if self._observed_ground is True
                                           and start_eye == self.position else None)
                            flat_walk_origin = (
                                (self._tick, self._pose_generation, self.position)
                                if (graph.allow_ladder or graph.allow_water or graph.allow_lower_slab_lane)
                                and start_eye == self.position
                                and self._observed_ground is not False and self._pending_landing is None
                                and self._fall_velocity is None and flat_walk_start(current) else None
                            )
                            planned_edit = plan.edits[0] if plan.edits else None
                            planned_passage = plan.passages[0] if plan.passages else None
                            next_action = min((action for action in (planned_edit, planned_passage) if action is not None),
                                              key=lambda action: plan.nodes.index(action.stance), default=None)
                            planned_edit = next_action if isinstance(next_action, NavigationEdit) else None
                            planned_passage = next_action if isinstance(next_action, NavigationPassage) else None
                            prefix = plan.nodes if next_action is None else plan.nodes[:plan.nodes.index(next_action.stance) + 1]
                            passage_pause = False
                            for index, cell in enumerate(prefix[:-1]):
                                if cell in opened_passages and prefix[index + 1] != cell:
                                    prefix = prefix[:index + 2]
                                    passage_pause = True
                                    planned_edit = planned_passage = None
                                    break
                            route = deque(prefix)
                            gap_walk_origin = gap_offcenter_origin = gap_entry_tail = None
                            gap_tail_started = False
                            gap_side_corridor = None
                            gap_side_frames = 0
                            gap_recenter_leading = False
                            gap_recenter_ahead = None
                            if adopted and flat_walk_origin is not None and walk_origin is not None and not any(self._velocity):
                                gap_source = next((a for a, b in pairwise(prefix) if _is_gap_jump(a, b)), None)
                                if gap_source is not None and walked_flat_to(gap_source, walk_origin):
                                    gap_walk_origin = gap_prediction_stamp()
                            elif (adopted and start_eye is None and isinstance(goal, FootGoal)
                                  and plan.status == "found" and not plan.edits and not plan.passages
                                  and not proof_handoffs and not terrain_prefix and not rolling
                                  and ordinary_land and not parkour_ground_cells and ladder_deck is None and water_footing is None
                                  and self.position_observation is not None
                                  and self.position_observation.position is self.position
                                  and self.position == self._input_position and self._observed_ground is True
                                  and self._jump_floor_y is None and not self._jump_was_pressed
                                  and not (self._sprint_key or self._sprinting or self._sneaking)
                                  and not any(self._velocity) and self._pending_landing is None
                                  and self._fall_velocity is None and self._unconfirmed_ground_release_tick is None
                                  and self._teleport_pending is None and flat_walk_start(current)
                                  and all(map(dry_cruise_stance, _walking_footprint(current[1], x, z)))):
                                gap_source = next((a for a, b in pairwise(prefix) if _is_gap_jump(a, b)), None)
                                offcenter = (self._tick, self._pose_generation, self.position), ()
                                checked = verified_flat_approach(gap_source, self.position, carried=offcenter) if gap_source is not None else ()
                                if len(checked) >= 2:
                                    heading = tuple(b-a for a,b in zip(checked[0], checked[1], strict=True))
                                    tail = tuple(a-b for a,b in zip(current, heading, strict=True))
                                    footprint = _walking_footprint(current[1], x, z)
                                    straight = all(tuple(b-a for a,b in zip(left,right,strict=True)) == heading
                                                   for left,right in pairwise(checked))
                                    centered_x = x - current[0] - .5
                                    centered_z = z - current[2] - .5
                                    longitudinal = centered_x * heading[0] + centered_z * heading[2]
                                    lateral = centered_x * heading[2] - centered_z * heading[0]
                                    # A slight lateral bias can miss the ordinary center check
                                    # while the entire dry starting footprint stays in one lane.
                                    centered_lane = (footprint == {current} and -.125 <= longitudinal <= 0
                                                     and abs(lateral) <= .1 + 1e-6)
                                    side_pose = self._input_position
                                    sx = side_pose[0] - current[0] - .5
                                    sz = side_pose[2] - current[2] - .5
                                    side_longitudinal = sx * heading[0] + sz * heading[2]
                                    side_lateral = sx * heading[2] - sz * heading[0]
                                    offset = -1 if side_lateral < 0 else 1
                                    perpendicular = (offset * heading[2], 0, -offset * heading[0])
                                    side = tuple(tuple(a + b for a, b in zip(cell, perpendicular, strict=True))
                                                 for cell in (tail, current))
                                    side_footprint = _walking_footprint(current[1], side_pose[0], side_pose[2])
                                    rooted_side = (self._foot_cell(side_pose) == current
                                                   and -.5 <= side_longitudinal <= -.3
                                                   and .28 <= abs(side_lateral) <= .35
                                                   and side_footprint == {tail, current, *side}
                                                   and all(graph.in_bounds(cell) and dry_cruise_stance(cell)
                                                           for cell in (tail, current, *side)))
                                    ahead = tuple(a + b for a, b in zip(current, heading, strict=True))
                                    front_root = (self._foot_cell(side_pose) == current
                                                  and checked[:2] == (current, ahead)
                                                  and .3 <= side_longitudinal < .5)
                                    rooted_front = (front_root and abs(side_lateral) <= .1 + 1e-6
                                                    and side_footprint == {current, ahead}
                                                    and all(map(dry_cruise_stance, (current, ahead))))
                                    front_side = tuple(tuple(a + b for a, b in zip(cell, perpendicular, strict=True))
                                                       for cell in (current, ahead))
                                    rooted_front_side = (front_root and .28 <= abs(side_lateral) <= .35
                                                         and side_footprint == {current, ahead, *front_side}
                                                         and all(graph.in_bounds(cell) and dry_cruise_stance(cell)
                                                                 for cell in (current, ahead, *front_side)))
                                    if (straight and (footprint == {tail, current} or centered_lane
                                                      or rooted_side or rooted_front or rooted_front_side)
                                            and graph.in_bounds(tail)):
                                        landing = prefix[prefix.index(gap_source)+1]
                                        gap_middle = tuple((a+b)//2 for a,b in zip(gap_source,landing,strict=True))
                                        reads = blocks._new_navigation_terrain_reads()
                                        with blocks._track_navigation_terrain(reads):
                                            extra_support = side if rooted_side else front_side if rooted_front_side else ()
                                            for px,py,pz in (tail, *checked, gap_middle, landing, *extra_support):
                                                for cy in range(py-1,py+4):
                                                    for layer in (0,1):
                                                        blocks.observed_block((px,cy,pz),layer=layer)
                                        gap_walk_origin = gap_prediction_stamp()
                                        if gap_walk_origin is not None:
                                            gap_offcenter_origin = offcenter
                                            gap_entry_tail = (tail, current, heading, plan, (gap_source,landing),
                                                              side_pose if rooted_side or rooted_front or rooted_front_side
                                                              else self._input_position, reads)
                                            if rooted_front_side:
                                                gap_side_corridor = (current, ahead, *front_side)
                                                gap_recenter_ahead = ahead
                                            elif rooted_front:
                                                gap_side_corridor = (current, ahead)
                                                gap_recenter_leading = True
                                            elif rooted_side:
                                                gap_side_corridor = (tail, current, *side)
                            if ordinary_land:
                                flat_watch.update(prefix)
                            notify_plan = on_plan is not None and adopted
                            if notify_plan:
                                report_adopted_plan(plan)
                            if emit_event is not None or notify_plan:
                                result = interrupted()
                                if result is not None:
                                    return result
                            # An ascent starts from rest, including after a flat approach to the ledge.
                            use_ground_velocity |= any(cell[1] > current_y for cell in prefix)
                            if contact_entry and (offset_tread or len(route) == 1
                                                  or not (graph.uses_tread(current, route[1])
                                                          or traversal_leg(current, route[1]))):
                                route.popleft()
                                use_ground_velocity = True
                                if route and offset_tread:
                                    if entry_edge(route[0]) is not True:
                                        invalidate("edge_unavailable")
                                        continue
                                    result = await cross_tread(current, [route[0]], offset_entry=True,
                                                               traversal=traversal_standing)
                                    if isinstance(result, NavigationResult):
                                        return result
                                    if result is not None:
                                        invalidate(result)
                                    else:
                                        anchor = route[0]
                                        if emit_event is not None:
                                            emit_event(NavigationEvent("transition_completed", original_goal,
                                                                       plan=active_plan))
                                            await asyncio.sleep(0)
                                    continue
                                if route:
                                    if (not edge_pose and not parkour_ground_cells and not cruise_has_footing(current_y)
                                            and reached_cell(current, x, z) and cruise_target(anchor, route) is not None):
                                        continue
                                    entry = self._navigation_entry_motion(graph, self._input_position, current, route[0])
                                    if isinstance(entry, _OrdinaryEdge) and entry.kind == "walk":
                                        edge_entry = deque(entry.path)
                                        feet = (x, y - 1.62, z)
                                        if blocks._overhangs_water(feet):
                                            shore_entry = self._navigation_shore_pose(blocks, current[1])
                                    elif isinstance(entry, _OrdinaryEdge):
                                        result = await cross_ordinary(
                                            entry, route[0], contact_ascent=(
                                                route[0][1] - current[1] == 1
                                                and self._idle_contact_at(blocks, current[1]) is not None))
                                        if isinstance(result, NavigationResult):
                                            return result
                                        if result is not None:
                                            invalidate(result)
                                        else:
                                            if not await retain_ordinary_transition_arrival(current, route[0]):
                                                active_plan = route = None
                                    else:
                                        invalidate("edge_unavailable")
                                else:
                                    release_walk_height = None
                                    release_ground_step = check_entry_coast
                                    await release_at_arrival(current)
                                continue

                            if (ordinary_land and use_ground_velocity and not direct_walk_failed
                                    and not terrain_prefix and next_action is None and not passage_pause
                                    and not proof_handoffs and sprint_start is None
                                    and follow_wake is None and near_anchor is None and not current_goal.moving_anchors()):
                                upcoming = prefix[1:]
                                extra = (cruise_target(anchor, upcoming)
                                         if rules.allow_sprinting and not parkour_ground_cells else None)
                                sprint_strip = sprint_runout(
                                    anchor, upcoming, extra, deck_walk=deck_walk, descent_walk=descent_walk,
                                    idle_contact=self._idle_contact_at(blocks, current_y),
                                )
                                if sprint_strip is None and direct_route(prefix):
                                    direct = False
                                    if plan.status == "found":
                                        direct = await walk_direct(prefix[-1])
                                    elif (window_origins is not None and isinstance(current_goal.goal, FootGoal)
                                          and current_goal.goal.position[1] == current_y and direct_grounded(current_y)):
                                        direct = await walk_direct(current_goal.goal.position, across_windows=True)
                                    if isinstance(direct, NavigationResult):
                                        return direct
                                    if direct:
                                        continue

                            if ascent_grounding is not None:
                                grounding, ascent_grounding = ascent_grounding, None
                                if (ordinary_land and planned_edit is None and planned_passage is None and not passage_pause
                                        and len(route) > 1
                                        and self._server_grounding is grounding and self._input_position is grounding[2]
                                        and self._observed_ground is True and at_center(current, x, z)
                                        and direct_route((current, route[1]))):
                                    continued = await walk_direct(route[1], ascent_landing=current)
                                    if isinstance(continued, NavigationResult):
                                        return continued
                                    if continued:
                                        if route is not None:
                                            route.popleft()
                                        continue

                        if (not rules._ordinary_steps_only and ordinary_land and use_ground_velocity and not direct_walk_failed
                                and not terrain_prefix and active_plan is not None and not active_plan.edits
                                and not active_plan.passages and not passage_pause and not proof_handoffs
                                and follow_wake is None and near_anchor is None and not current_goal.moving_anchors()
                                and self._velocity == (0., 0., 0.) and direct_grounded(anchor[1], ice=True)
                                and _dry_ice_stance(blocks, anchor)):
                            leg = ice_straight_leg(anchor, route)
                            if leg is not None:
                                # A fully observed ice field can also use the existing direct shortcut.
                                destination = route[-1]
                                if (destination != leg and active_plan.status == "found"
                                        and isinstance(current_goal.goal, FootGoal)
                                        and destination == current_goal.goal.position
                                        and all(node[1] == anchor[1] and _dry_ice_stance(blocks, node) for node in route)):
                                    advanced = await walk_direct(destination, ice=True)
                                    if advanced:
                                        leg = destination
                                else:
                                    advanced = False
                                if not advanced:
                                    advanced = await walk_direct(leg, ice=True)
                                if isinstance(advanced, NavigationResult):
                                    return advanced
                                if advanced:
                                    if route is not None:
                                        while route[0] != leg:
                                            route.popleft()
                                        anchor = leg
                                        rolling = False
                                        corner_corridor = last_cruise_corridor = recenter_corridor = None
                                        if len(route) > 1:
                                            route.popleft()
                                    continue

                        if gap_side_corridor is not None:
                            tail, entry, axis, entry_plan, pair, captured, reads = gap_entry_tail
                            corridor = gap_side_corridor
                            pose = self._input_position
                            if (remaining <= 0 or gap_side_frames >= 12):
                                return outcome("budget")
                            if (active_plan is not entry_plan or anchor != entry or route[0] != entry
                                    or pose is None or self._foot_cell(pose) != entry
                                    or (gap_side_frames == 0 and pose is not captured)
                                    or not (ordinary_land and use_ground_velocity)
                                    or not self._standard_ground_motion(blocks)
                                    or gap_prediction_stamp() != gap_walk_origin):
                                return abandon("unknown", "edge_unavailable")
                            px, _, pz = pose
                            side_x, side_z = (axis[0], axis[2]) if gap_recenter_leading else (axis[2], -axis[0])
                            settled_cells = ({entry} if gap_recenter_leading else
                                             {entry, gap_recenter_ahead} if gap_recenter_ahead is not None else
                                             {tail, entry})
                            delta = (entry[0] + .5 - px) * side_x + (entry[2] + .5 - pz) * side_z
                            side_v = self._velocity[0] * side_x + self._velocity[2] * side_z
                            neutral = (abs(delta) <= .05 and side_v == 0.
                                       and _walking_footprint(entry[1], px, pz).issubset(settled_cells))
                            yaw = math.atan2(-axis[0], axis[2])
                            self._set_facing(self._rotation[0], math.degrees(yaw))
                            directions = (0., 0.) if neutral else self._ground_target_directions(
                                delta * side_x, delta * side_z, yaw)
                            if directions is None:
                                return abandon("unknown", "edge_unavailable")
                            if max(map(abs, directions)) <= .01:
                                directions = (0., 0.)
                            proposal = None

                            def checked_side(origin, target):
                                nonlocal proposal
                                if (origin is not pose or self._input_position is not pose
                                        or active_plan is not entry_plan or not dimension_is_current()
                                        or self._stop_requested or self._teleport_pending is not None
                                        or gap_prediction_stamp() != gap_walk_origin
                                        or not self._standard_ground_motion(blocks)
                                        or not blocks._navigation_terrain_current(reads)):
                                    raise _StraightWalkUnsafe
                                dx, dz = target[0] - origin[0], target[2] - origin[2]
                                if abs(dx * side_z - dz * side_x) > 1e-12:
                                    raise _StraightWalkUnsafe
                                check_cruise_step(origin, target, corridor=corridor)
                                check_level_coast(origin, target, stay_in=entry)
                                proposal = origin, target

                            def commit_side(_tick):
                                nonlocal release_input
                                if (stop := interrupted()) is not None:
                                    raise _WalkInterrupted(stop)
                                if proposal is None:
                                    raise _StraightWalkUnsafe
                                checked_side(*proposal)
                                release_input |= max(map(abs, directions)) > 1e-12

                            release_ground_step = partial(check_cruise_coast, corridor=corridor)
                            frame_tick = self._tick
                            try:
                                completed_slot = await send_ground_frame(
                                    directions, {"on_transport_send": commit_side}, checked_side,
                                    perf_counter_ns() if walk_slot_ns is None else walk_slot_ns,
                                    track_walk=True,
                                )
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            gap_side_frames += 1
                            remaining -= 1
                            submitted += int(max(map(abs, directions)) > .01)
                            if neutral:
                                if (last_ground_release != (frame_tick, gap_walk_origin, entry_plan)
                                        or proposal is None or self._input_position is not proposal[1]
                                        or active_plan is not entry_plan
                                        or gap_prediction_stamp() != gap_walk_origin
                                        or not blocks._navigation_terrain_current(reads)
                                        or any(self._velocity)):
                                    return abandon("unknown", "edge_unavailable")
                                gap_entry_tail = (tail, entry, axis, entry_plan, pair, self._input_position, reads)
                                if gap_recenter_ahead is not None:
                                    gap_side_corridor = (entry, gap_recenter_ahead)
                                    gap_recenter_ahead = None
                                    gap_recenter_leading = True
                                    gap_side_frames = 0
                                else:
                                    gap_side_corridor = None
                            walk_completed_ns = perf_counter_ns()
                            walk_slot_ns = await wait_walk_slot(_next_input_slot(completed_slot, walk_completed_ns))
                            continue

                        extra = None if parkour_ground_cells else cruise_target(anchor, route)
                        corner = None
                        if not parkour_ground_cells and (corner_corridor is None or current == route[0]):
                            # An active turn's exit can be the next pivot. Keep its corridor
                            # until the next pivot and exit alone can contain the full coast.
                            allow_wide = corner_corridor is None and skipped_corner != (anchor, route[0])
                            corner = corner_clearance(anchor, route, allow_wide=allow_wide)
                        wide_corner = corner is not None and len(corner) > 2
                        turning = False
                        if corner is not None and current == corner[0] and not reached_cell(current, x, z):
                            pivot = corner[0]
                            if wide_corner:
                                along = ((x - pivot[0] - .5) * (pivot[0] - anchor[0])
                                         + (z - pivot[2] - .5) * (pivot[2] - anchor[2]))
                                turning = -.09 <= along <= .20
                            else:
                                turning = _walking_footprint(pivot[1], x, z).issubset(corner)
                        through_center = extra is not None and current == route[0] and (
                            (x - current[0] - 0.5) * (current[0] - anchor[0])
                            + (z - current[2] - 0.5) * (current[2] - anchor[2]) >= 0
                        )
                        stopped_here = reached_cell(route[0], x, z)
                        ladder_top = False
                        if len(route) > 1 and route[0] == current and graph.ladder_edge(current, route[1]) is True:
                            ladder = _ladder_descent_geometry(current, route[1])
                            if ladder is not None:
                                lateral, forward = ladder.offsets(x, z)
                                ladder_top = abs(lateral) <= 0.20 and forward >= 1.30
                        # The stair executor must validate the starting stripe before any recentering.
                        door_stair_start = (not stopped_here and current == anchor == route[0] and len(route) > 1
                                            and is_stair_ascent(current, route[1]) and graph.is_door(route[1]))
                        starting_route = current == anchor == route[0] and len(route) > 1
                        entering_traversal = starting_route and graph.uses_traversal(current, route[1])
                        entering_tread = starting_route and graph.uses_tread(current, route[1])
                        tread_start = entering_traversal and traversal_leg(current, route[1])
                        if entering_tread and not tread_start:
                            height = tread_contact()
                            tread_start = (height is not None and height is not False
                                           and tread_direct(blocks, (x, height, z), route[1]) is True)
                        tread_align = entering_tread and not tread_start
                        if (route[0][1] == current_y and not tread_align
                                and (stopped_here or through_center or ladder_top or door_stair_start or tread_start)):
                            if len(route) == 1 and await finish_walk_segment():
                                continue
                            if stopped_here:
                                rolling = False
                                release_walk_height = None
                                # An edge entry keeps its coast check until ordinary movement takes over.
                                if release_ground_step is not check_entry_coast:
                                    release_ground_step = None
                            corner_corridor = corner = recenter_corridor = None
                            wide_corner = False
                            anchor = route.popleft()
                            if not route:
                                if (planned_edit is not None or planned_passage is not None or passage_pause
                                        or (active_plan is not None and active_plan.status == "partial")):
                                    await release_at_arrival(anchor)
                                    continue
                                matches, faces = graph.check_goal(current_goal, anchor, eye=(x, y, z),
                                                                  visibility_standing=visibility_standing)
                                if matches is not True:
                                    invalidate("goal_unmatched")
                                    continue
                                point = _aim_point(faces)
                                if point is not None:
                                    await self.look_at(point)
                                if legacy and aimed_cell is not None:
                                    if remaining <= 0:
                                        return outcome("budget")
                                    remaining -= 1
                                await release_at_arrival(anchor)
                                continue
                            if parkour_ground_cells and self._observed_ground is False:
                                next_cell = route[0]
                                if (next_cell[1] == anchor[1]
                                        and abs(next_cell[0] - anchor[0]) + abs(next_cell[2] - anchor[2]) == 1
                                        and blocks._parkour_support((next_cell[0], next_cell[1] - 1, next_cell[2])) is True):
                                    parkour_ground_cells = (anchor, next_cell)
                                elif (graph.edge(anchor, next_cell) is True
                                      or parkour_chain(anchor, next_cell) is None):
                                    return abandon("unknown", "landing_unconfirmed")
                            else:
                                parkour_ground_cells = ()
                            edge = walk_leg(anchor, route[0], live_departure=current == anchor)
                            if edge is not True:
                                stopped = invalidate_walk_leg(anchor, route[0], edge, live_departure=current == anchor)
                                if stopped is not None:
                                    return stopped
                                continue
                            extra = cruise_target(anchor, route)

                        if (ordinary_land and use_ground_velocity and remaining > 0 and window_origins is not None
                                and active_plan is not None and active_plan.status == "partial"
                                and not terrain_prefix and not active_plan.edits and not active_plan.passages
                                and not passage_pause and not proof_handoffs
                                and sprint_start is None and near_anchor is None and follow_wake is None
                                and isinstance(current_goal.goal, FootGoal) and current_goal.goal.position[1] == current_y
                                and len(route) == 1 and route[0] == active_plan.endpoint
                                and direct_route((anchor, route[0])) and direct_grounded(current_y)):
                            stance = route[0]
                            exit_cell = tuple(b + (b - a) for a, b in zip(anchor, stance, strict=True))
                            attempt = active_plan, blocks._navigation_revision
                            if local_window_attempt != attempt and not graph.in_bounds(exit_cell):
                                local_window_attempt = attempt
                                staged = await direct_window_handoff(current, current_goal, exit_cell,
                                                                     approach=(stance, exit_cell))
                                if isinstance(staged, NavigationResult):
                                    return staged
                                if staged is None:
                                    continue
                                continued = await walk_direct(exit_cell, local_crossing=staged)
                                if isinstance(continued, NavigationResult):
                                    return continued
                                if continued:
                                    continue

                        idle_contact = self._idle_contact_at(blocks, current_y)
                        sprint_strip = sprint_runout(anchor, route, extra, deck_walk=deck_walk, descent_walk=descent_walk,
                                                    idle_contact=idle_contact)
                        if sprint_start is not None and sprint_strip is None:
                            result = await brake_sprint()
                            if result is not None:
                                return result
                            continue

                        treads = None
                        traversal = traversal_leg(anchor, route[0])
                        if graph.ladder_platform_edge(anchor, route[0]) is True:
                            transition = cross_ladder_platform
                        elif graph.ladder_edge(anchor, route[0]) is True:
                            transition = climb_ladder if route[0][1] > anchor[1] else descend_ladder
                        elif traversal:
                            transition = cross_tread
                        elif idle_contact is not None and route[0][1] - anchor[1] == 1:
                            landing = route[0]
                            edge = self._proved_axis_ascent_edge(graph, anchor, landing)
                            if not isinstance(edge, _OrdinaryEdge):
                                return abandon("unknown", "landing_unconfirmed")
                            if await finish_walk_segment():
                                continue
                            result = await cross_ordinary(edge, landing, contact_ascent=True)
                            if isinstance(result, NavigationResult):
                                return result
                            if result is not None:
                                invalidate(result)
                            else:
                                if not await retain_ordinary_transition_arrival(anchor, landing):
                                    active_plan = route = None
                            continue
                        elif ((_is_gap_jump(anchor, route[0]) or anchor[1] - route[0][1] == 1)
                                and not graph.uses_tread(anchor, route[0])
                                and graph.edge(anchor, route[0], allow_ordinary=False) is not True):
                            landing = route[0]
                            edge = graph.ordinary_edge(anchor, landing, start=ordinary_departure)
                            drop_departure = None
                            if (edge is None and ordinary_land
                                    and graph.edge(anchor, landing, allow_ordinary=False) is False
                                    and self._navigation_supported_drop_start(blocks, anchor, landing) is not None):
                                if await finish_walk_segment():
                                    continue
                                if release_input:
                                    if not await release(budgeted=True):
                                        return outcome("budget")
                                    release_input = False
                                    continue
                                drop_departure = supported_drop_departure(anchor, landing)
                                if drop_departure is not None:
                                    edge = graph.ordinary_edge(anchor, landing, start=drop_departure)
                                    if isinstance(edge, _OrdinaryEdge) and edge.kind != "drop":
                                        edge = None
                            if not isinstance(edge, _OrdinaryEdge):
                                invalidate("edge_unavailable")
                                continue
                            result = await cross_ordinary(edge, landing, departure=drop_departure,
                                                          supported_drop=drop_departure is not None)
                            if isinstance(result, NavigationResult):
                                return result
                            if result is not None:
                                invalidate(result)
                            else:
                                completion_stamp = transition_completion_stamp()
                                landing_pose = self._input_position
                                landing_stamp = None
                                if (_is_gap_jump(anchor, landing) and len(route) > 1 and isinstance(goal, FootGoal)
                                        and active_plan is not None and active_plan.status == "found"
                                        and not (active_plan.edits or active_plan.passages or terrain_prefix
                                                 or planned_edit or planned_passage or edit_submitted or proof_handoffs
                                                 or passage_pause or passage_hold or opened_passages or pressure_passages
                                                 or unrestored_passage)
                                        and self._foot_cell(landing_pose) == landing and horizontal_speed() < _REST_SPEED):
                                    landing_stamp = gap_prediction_stamp()
                                    if landing_stamp is not None:
                                        # Observe changes to the new flat suffix even during the completion callback.
                                        flat_watch.update(route)
                                if emit_event is not None:
                                    emit_event(NavigationEvent("transition_completed", original_goal,
                                                               plan=active_plan))
                                    if landing_stamp is not None:
                                        await asyncio.sleep(0)
                                if landing_stamp is not None:
                                    if (self._input_position is not landing_pose or self._teleport_pending is not None
                                            or gap_prediction_stamp() != landing_stamp):
                                        invalidate("position_changed")
                                        continue
                                    first = route[1]
                                    if (direct_route((landing, first)) and dry_cruise_stance(landing)
                                            and dry_cruise_stance(first)):
                                        lx, ly, lz = landing_pose
                                        feet = lx, ly - 1.62, lz
                                        target = first[0] + .5, feet[1], first[2] + .5
                                        if blocks._level_walk_clearance(feet, target) is not True:
                                            invalidate("edge_unavailable")
                                            continue
                                    anchor_transition_suffix(landing)
                                    continue
                                if not await retain_ordinary_transition_arrival(anchor, landing, completion_stamp=completion_stamp):
                                    active_plan = route = None
                            continue
                        elif is_stair_ascent(anchor, route[0]):
                            transition = cross_stair
                            if not graph.is_door(route[0]):
                                treads, platforms = tread_run(anchor, route)
                                if platforms or self._observed_ground is None:
                                    transition = cross_tread
                        elif is_stair_ascent(route[0], anchor):
                            transition = descend_stair
                        elif tread_align or graph.uses_tread(anchor, route[0]):
                            transition = cross_tread
                        elif (route_allows_parkour() and graph.edge(anchor, route[0]) is not True
                              and (chain := parkour_chain(anchor, route[0])) is not None):
                            transition = cross_parkour_chain
                        elif _is_gap_jump(anchor, route[0]):
                            transition = cross_gap
                        elif _is_stone_ledge_drop(anchor, route[0]):
                            transition = descend_stone_ledge
                        elif route_allows_parkour() and graph.parkour_edge(anchor, route[0]) is True:
                            transition = cross_parkour
                        elif ((water_span := _water_crossing_span(anchor, route[0])) is not None
                              and (not _is_lower_slab_lane(anchor, route[0])
                                   or isinstance(graph._water_shore(anchor, route[0], water_span),
                                                 (tuple, _RoofedWaterShore, _WadingShore)))):
                            transition = cross_water
                        elif _is_lower_slab_lane(anchor, route[0]):
                            transition = cross_lower_slab_lane
                        elif route[0][1] > anchor[1]:
                            landing = route[0]
                            edge = self._proved_axis_ascent_edge(graph, anchor, landing)
                            supported_ascent = False
                            departure = None
                            if (not isinstance(edge, _OrdinaryEdge) and ordinary_land and not legacy
                                    and active_plan is not None and not (active_plan.edits or active_plan.passages
                                        or proof_handoffs or terrain_prefix or opened_passages or pressure_passages)
                                    and self._navigation_supported_ascent_start(blocks, anchor, landing) is not None):
                                edge = self._proved_axis_ascent_edge(graph, anchor, landing, supported_ascent=True)
                                supported_ascent = isinstance(edge, _OrdinaryEdge)
                                if supported_ascent:
                                    departure = partial(self._navigation_supported_ascent_start, blocks, anchor, landing)
                            if isinstance(edge, _OrdinaryEdge):
                                if await finish_walk_segment():
                                    continue
                                result = await cross_ordinary(edge, landing, contact_ascent=True,
                                                              supported_ascent=supported_ascent, departure=departure)
                                if isinstance(result, NavigationResult):
                                    return result
                                if result is not None:
                                    if supported_ascent:
                                        # A lost launch witness or contradicted prediction cannot
                                        # authorize another jump via the older ascent sender.
                                        if (stop := interrupted()) is not None:
                                            return stop
                                        return abandon("unknown", result)
                                    invalidate(result)
                                else:
                                    if not await retain_ordinary_transition_arrival(anchor, landing):
                                        active_plan = route = None
                                continue
                            transition = ascend
                        elif route[0][1] < anchor[1]:
                            transition = descend
                        else:
                            transition = None
                        if transition is not None:
                            if idle_contact is not None and transition is not cross_tread:
                                return abandon("unknown", "landing_unconfirmed")
                            transition_tick = self._tick
                            if await finish_walk_segment():
                                continue
                            water_runout = None
                            if (deck_walk or water_footing is not None
                                    or (descent_walk and transition is not descend
                                        and (transition is not ascend or graph.ascent_jump_boost != 0))):
                                return abandon("unknown", "edge_unavailable")
                            if transition is cross_water:
                                shore = graph._water_shore(anchor, route[0], water_span)
                                if isinstance(shore, (tuple, _RoofedWaterShore, _WadingShore)) and not water_entry_fits(shore):
                                    invalidate("edge_unavailable")
                                    continue
                            if transition is cross_tread:
                                if treads is None:
                                    treads, platforms = tread_run(anchor, route, traversal=traversal)
                                finishing = (planned_edit is None and active_plan is not None
                                             and active_plan.status == "found" and len(treads) == len(route)
                                             and (graph.tread_kind(treads[-1]) is not None or traversal)
                                             and current_goal.has_near_goal())
                                fall_goal = None
                                runout = ()
                                if (isinstance(current_goal.goal, FootGoal) and active_plan is not None
                                        and active_plan.status == "found" and not active_plan.edits
                                        and not active_plan.passages and not passage_pause):
                                    tail = tuple(islice(route, len(treads), None))
                                    last = treads[-1]
                                    if not tail or (all(cell[1] == last[1] for cell in tail)
                                            and sum(abs(a - b) for a, b in zip(last[::2], tail[-1][::2])) == len(tail)
                                            and (last[0] == tail[-1][0] or last[2] == tail[-1][2])):
                                        fall_goal, runout = current_goal, tail
                                result = await cross_tread(anchor, treads, platforms=platforms,
                                                           arrival_goal=current_goal if finishing else None,
                                                           fall_goal=fall_goal, runout=runout, traversal=traversal)
                            elif transition is cross_lower_slab_lane:
                                continuation = route[1] if len(route) > 1 else None
                                result = await transition(anchor, route[0], continuation=continuation)
                            elif transition is descend:
                                result = await transition(anchor, route[0], terminal=len(route) == 1,
                                                          descent_footing=descent_walk)
                            elif transition is ascend:
                                result = await transition(anchor, route[0], descent_footing=descent_walk,
                                                          transition_tick=transition_tick)
                            elif transition is cross_parkour_chain:
                                result = await transition(anchor, route[0], chain)
                            else:
                                result = await transition(anchor, route[0])
                            water_window_approach = None
                            if isinstance(result, _OrdinaryAscentLanding):
                                accepted_level = result.cell[1]
                                use_ground_velocity = True
                                if active_plan is not None and result.replan_grounding is not None:
                                    ascent_grounding = result.replan_grounding
                                result = None
                            if isinstance(result, str):
                                invalidate(result)
                            elif result is not None:
                                if stair_release_unconfirmed and result.reason is None:
                                    return replace(result, reason="input_release_unconfirmed")
                                return result
                            else:
                                if transition in (cross_parkour, cross_parkour_chain):
                                    # The flight settled on this platform. Continue through the ordinary arrival checks.
                                    anchor = route[0]
                                    parkour_ground_cells = (anchor,)
                                    parkour_landing_stamp = parkour_pose_stamp()
                                if active_plan is not None:
                                    completion_stamp = transition_completion_stamp()
                                    if emit_event is not None:
                                        emit_event(NavigationEvent("transition_completed", original_goal, plan=active_plan))
                                        # A synchronous observer may cancel before the next input can suspend.
                                        await asyncio.sleep(0)
                                    if (transition in (ascend, descend) and ascent_grounding is None
                                            and route[0] != active_plan.endpoint
                                            and await retain_ordinary_transition_arrival(anchor, route[0],
                                                                                         completion_stamp=completion_stamp)):
                                        continue
                                    if transition is cross_tread:
                                        for _ in range(len(treads) - 1):
                                            route.popleft()
                                        anchor = route[0]
                                        continue
                                    if active_plan.status == "partial":
                                        if (transition is cross_water and len(route) > 1
                                                and planned_edit is None and planned_passage is None):
                                            # The dry coast can have reached the next node already. Keep
                                            # the checked suffix through the normal window handoff.
                                            anchor = route.popleft()
                                            continue
                                        if route[0] == active_plan.endpoint:
                                            anchor = route[0]
                                            continue
                                        resume_handoffs = proof_handoffs
                                    active_plan = None
                                if parkour_ground_cells:
                                    continue
                            route = aimed_cell = corner_corridor = None
                            continue
                        if remaining <= 0:
                            if (ordinary_land and planned_edit is None and planned_passage is None and not passage_pause
                                    and (active_plan is None or active_plan.status == "found")
                                    and len(route) == 1 and current == route[0]
                                    and release_input and use_ground_velocity and at_center(current, x, z)
                                    and (self._observed_ground is True or descent_walk) and self._teleport_pending is None
                                    and dry_cruise_stance(current) and self._standard_ground_motion(blocks)):
                                if await finish_walk_segment():
                                    continue
                                # Reuse normal arrival checks after the existing two neutral cleanup frames.
                                await release_at_arrival(current)
                                budget_arrival = True
                                continue
                            return outcome("budget")
                        aim = route[0] if extra is None else extra
                        if turning:
                            aim = route[1]
                        cell_x, _, cell_z = aim
                        walk_height = None
                        if anchor == route[0] and carpet_overlap is not None:
                            walk_height = carpet_walk_height = partial(carpet_height, carpet_overlap)
                        elif carpet_leg(anchor, route[0]):
                            walk_height = carpet_walk_height = partial(carpet_height, (anchor, route[0]))
                        elif grass_path_walking is not None and anchor[1] == route[0][1]:
                            first, second = anchor, route[0]
                            if (blocks._dry_grass_path_stance(first) is True
                                    and blocks._flat_stance(second, allow_vegetation=True) is True):
                                walk_height = path_walk_height = partial(path_height, first, second)
                            elif (blocks._dry_grass_path_stance(second) is True
                                    and blocks._flat_stance(first, allow_vegetation=True) is True):
                                walk_height = path_walk_height = partial(path_height, second, first)
                        walk_args = {} if walk_height is None else {"walk_height": walk_height}
                        door_exit = graph.is_door(anchor)
                        door_entry = graph.is_door(route[0])
                        if descent_walk:
                            if walk_height is not None or door_entry or door_exit:
                                return abandon("unknown", "edge_unavailable")
                            walk_args["descent_footing"] = self._predicted_descent
                        paced_walk = ordinary_land and use_ground_velocity and not (deck_walk or door_entry or door_exit)
                        if gap_walk_origin is not None and (
                            not paced_walk or walk_height is not None or gap_prediction_stamp() != gap_walk_origin
                        ):
                            gap_walk_origin = None
                        if not paced_walk and await finish_walk_segment():
                            continue
                        passage_stop = None
                        if recoverable_sprint():
                            if door_entry or door_exit:
                                passage_stop = partial(check_door_step, source=anchor, destination=route[0],
                                                       neutral_sprint=True)
                            elif (walk_height is None and is_passage_runout(_walking_footprint(current_y, x, z))):
                                passage_stop = check_level_coast
                        if passage_stop is not None:
                            if await finish_walk_segment():
                                continue
                            try:
                                await release_sprint(None, walk_args, passage_coast=passage_stop)
                            except _PassagePlayerBlocked:
                                if not await wait_passage_frame(brake=passage_stop, walk_height=walk_height):
                                    return outcome("budget")
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            continue
                        if use_ground_velocity or door_entry or door_exit:
                            # Door motion must use the swept check even without ground velocity.
                            dx, dz = cell_x + 0.5 - x, cell_z + 0.5 - z
                            if wide_corner and not turning:
                                dx += .16 * (cell_x - anchor[0])
                                dz += .16 * (cell_z - anchor[2])
                            if door_entry and not door_exit and current == anchor:
                                axis, low_side = blocks._open_door_panel(route[0])
                                offset = self._input_position[axis] - (anchor[axis] + .5)
                                if (-offset if low_side else offset) > .5 - _DOOR_PANEL_INSET:
                                    # First steer away from the panel while still outside the doorway.
                                    dx, dz = (-offset, 0) if axis == 0 else (0, -offset)
                            directions = ground_directions(dx, dz)
                            if directions is None:
                                return abandon("unreachable", "edge_unavailable")
                            if door_exit and anchor != route[0]:
                                directions = tuple(max(-.65, min(.65, v)) for v in directions)
                            rolling |= extra is not None
                            validate = corridor = passage_validate = None
                            contact_cruise = None
                            chained_proposal = None
                            if parkour_ground_cells:
                                if remaining < 3:
                                    return outcome("budget")
                                validate = check_parkour_ground_step
                                walk_args["predict_grounded"] = True
                            elif deck_walk:
                                corridor = ladder_deck[1]
                                validate = partial(check_cruise_step, corridor=corridor)
                                walk_args["predict_grounded"] = True
                            elif water_walk:
                                corridor = (anchor, route[0], aim)
                                walk_args["predict_grounded"] = True
                            elif door_entry or door_exit:
                                door_step = passage_validate = partial(check_door_step, source=anchor, destination=route[0])

                                def validate(origin, proposal):
                                    nonlocal release_input, release_ground_step, release_walk_height
                                    door_step(origin, proposal)
                                    release_input = True
                                    release_ground_step = door_step
                                    release_walk_height = walk_height
                            elif wide_corner or turning or corner_corridor is not None:
                                corridor = corner if wide_corner or turning else corner_corridor
                                if extra is not None:
                                    corridor += (extra,)
                            elif rolling:
                                corridor = (anchor, route[0], aim)
                                if anchor == route[0] and recenter_corridor is not None:
                                    corridor += recenter_corridor
                                if (idle_contact is not None and walk_height is None
                                        and not cruise_has_footing(anchor[1])):
                                    contact_cruise = partial(check_contact_cruise, corridor=corridor)
                            elif walk_height is not None:
                                validate = partial(check_surface_coast, walk_height)
                            if corridor is not None and not deck_walk and contact_cruise is None:
                                if (not all(map(cruise_stance(anchor[1], y), corridor))
                                        and mixed_cruise(corridor)):
                                    gap_walk_origin = None
                                    walk_height = partial(mixed_surface_height, corridor)
                                    walk_args["walk_height"] = walk_height
                                    step_check = partial(check_surface_coast, walk_height)
                                else:
                                    step_check = partial(check_cruise_step, corridor=corridor)
                                if turning and corner_corridor is not None:
                                    def validate(origin, proposal):
                                        nonlocal chained_proposal
                                        step_check(origin, proposal)
                                        chained_proposal = proposal
                                else:
                                    validate = step_check
                            if sprint_strip is not None and directions[1] >= _SPRINT_FORWARD_THRESHOLD:
                                gap_walk_origin = None
                                paced_walk = False
                                if await finish_walk_segment():
                                    continue
                                if sprint_start is None:
                                    sprint_start = self._tick, self._pose_generation
                                    self._sprint_key = True
                                sprint_corridor = sprint_strip
                                corridor = sprint_strip
                                validate = partial(check_cruise_step, corridor=corridor, sprinting=True)
                                walk_args["track_controls"] = True
                            elif sprint_start is not None:
                                result = await brake_sprint()
                                if result is not None:
                                    return result
                                continue
                            # A server-side sprint burst can outlive local sprint state.
                            # Give it one geometry-checked release, never a boosted drive.
                            if (sprint_start is None and corridor is not None and not door_entry and not door_exit
                                    and recoverable_sprint(corridor)):
                                if await finish_walk_segment():
                                    continue
                                try:
                                    previous_walk = self._tick - 1 if water_runout is None else None
                                    await release_sprint(corridor, walk_args, last_walk_tick=previous_walk)
                                except _StraightWalkUnsafe:
                                    return abandon("unknown", "edge_unavailable")
                                continue
                            # The checked neutral sprint release above preserves dry contact.
                            checked_offcenter_tail = False
                            if gap_walk_origin is not None:
                                if not self._standard_ground_motion(blocks):
                                    gap_walk_origin = None
                                elif gap_entry_tail is not None and (not gap_tail_started
                                        or gap_entry_tail[0] in _walking_footprint(current_y,x,z)):
                                    tail, entry, axis, entry_plan, _, captured_local, entry_reads = gap_entry_tail
                                    next_straight = tuple(a+b for a,b in zip(entry,axis,strict=True))
                                    if not (paced_walk and anchor == entry and route[0] in (entry, next_straight) and not turning):
                                        return abandon("unknown", "edge_unavailable")
                                    exact_corridor = tail, entry, next_straight
                                    entry_proposal = None

                                    def check_entry_tail(origin, proposal):
                                        nonlocal entry_proposal
                                        if (self._input_position is not origin or active_plan is not entry_plan
                                                or not self._standard_ground_motion(blocks)
                                                or gap_prediction_stamp() != gap_walk_origin
                                                or (not gap_tail_started and origin is not captured_local)
                                                or not blocks._navigation_terrain_current(entry_reads)):
                                            raise _StraightWalkUnsafe
                                        if sum((proposal[i]-origin[i])*axis[i] for i in (0,2)) < -1e-12:
                                            raise _StraightWalkUnsafe
                                        check_cruise_step(origin, proposal, corridor=exact_corridor)
                                        entry_proposal = origin, proposal

                                    def commit_entry_tail(_tick):
                                        if entry_proposal is None or self._stop_requested or not dimension_is_current():
                                            raise _StraightWalkUnsafe
                                        check_entry_tail(*entry_proposal)

                                    validate = check_entry_tail
                                    walk_args["on_transport_send"] = commit_entry_tail
                                    checked_offcenter_tail = True
                                elif validate is None:
                                    validate = partial(check_cruise_step, corridor=(anchor, route[0]))
                            send_slot_ns = None
                            if paced_walk:
                                send_slot_ns = perf_counter_ns() if walk_slot_ns is None else walk_slot_ns
                                walk_pose = self._last_correction_tick, self._pose_generation
                            frame_tick = self._tick
                            track_walk = paced_walk and walk_height is None and not (descent_walk or water_walk)
                            walk_pos = self._input_position
                            walk_contact = (self._unreported_ground_pose(blocks)
                                            if track_walk and isinstance(goal, NearXZGoal)
                                            and not parkour_ground_cells and contact_cruise is None else None)
                            try:
                                if not parkour_ground_cells:
                                    send_slot_ns = await send_ground_frame(
                                        directions, walk_args, validate, send_slot_ns,
                                        passage_validate=passage_validate, track_walk=track_walk, contact_cruise=contact_cruise,
                                    )
                                    if checked_offcenter_tail:
                                        gap_tail_started = True
                                else:
                                    if max(map(abs, directions)) > .01:
                                        walk_args["on_transport_send"] = mark_walkoff_submission
                                    async with control_window(parkour_control_deadline):
                                        send_slot_ns = await send_ground_frame(directions, walk_args, validate, send_slot_ns)
                                    unsettled_walkoff = None
                            except _PassagePlayerBlocked as obstruction:
                                if isinstance(obstruction, _PassageRunoutBlocked):
                                    bypassed = await sidestep_passage(obstruction)
                                    if isinstance(bypassed, NavigationResult):
                                        return bypassed
                                    if bypassed:
                                        continue
                                if not await wait_passage_frame(brake=validate or check_level_coast, walk_height=walk_height):
                                    return outcome("budget")
                                continue
                            except _StraightWalkUnsafe:
                                if deck_walk or descent_walk or water_walk:
                                    return abandon("unknown", "edge_unavailable")
                                if recoverable_sprint() and (passage_validate is not None or (
                                        walk_height is None and is_passage_runout(_walking_footprint(current_y, x, z)))):
                                    continue
                                if wide_corner:
                                    skipped_corner = (anchor, route[0])
                                    continue
                                if not turning:
                                    # A new own position correction can invalidate the previous
                                    # corner corridor. Drop that proof and use the regular planner
                                    # from the new pose, never a widened old corridor.
                                    if (track_walk and self._tick == frame_tick
                                            and rules.max_digs == rules.max_placements == 0
                                            and not (rules.allow_open_doors or rules.open_passages or rules.pressure_passages)
                                            and active_plan is not None and not (active_plan.edits or active_plan.passages)
                                            and self._teleport_pending is None
                                            and self._position_sequence != self._external_motion_position_sequence
                                            and self._observed_ground is True and self._ordinary_prediction_pose() is not None
                                            and _fresh_walk_correction(
                                                self.position_observation, self._input_position,
                                                route_observation_sequence, recovered_walk_cells,
                                                self._foot_cell(self._input_position), remaining=remaining,
                                                expired=expired(), stopped=self._stop_requested)):
                                        recovered_walk_cells.add(self._foot_cell(self._input_position))
                                        dry_paced_step = None
                                        rolling = False
                                        # Release on the freshly corrected ground pose using
                                        # the existing live dry-coast proof, not the old corridor.
                                        release_ground_step = check_dry_planning_coast
                                        release_direct_coast = True
                                        invalidate("position_changed")
                                        continue
                                    return abandon("unknown", "edge_unavailable")
                                # Keep braking toward the pivot until the projected turn fits.
                                turning = False
                                pivot = route[0]
                                corridor = corner_corridor or (anchor, pivot)
                                directions = ground_directions(pivot[0] + .5 - x, pivot[2] + .5 - z)
                                try:
                                    validate = partial(check_cruise_step, corridor=corridor)
                                    send_slot_ns = await send_ground_frame(directions, {}, validate, send_slot_ns,
                                                                            track_walk=track_walk)
                                except _StraightWalkUnsafe:
                                    return abandon("unknown", "edge_unavailable")
                            finally:
                                if walk_height is not None and walk_height is path_walk_height and self._tick != frame_tick:
                                    release_input = True
                                    release_walk_height = walk_height
                            walk_end = self._input_position
                            if walk_contact is not None and walk_contact == self._unreported_ground_pose(blocks):
                                if walk_pos != walk_end:
                                    dry_paced_step = active_plan, walk_contact, walk_pos, walk_end
                                elif dry_paced_step is not None and dry_paced_step[-1] is walk_pos:
                                    dry_paced_step = (*dry_paced_step[:-1], walk_end)
                            else:
                                dry_paced_step = None
                            if chained_proposal is not None and self._input_position is not chained_proposal:
                                # A synchronized pose superseded the proposed turn during its send.
                                turning = False
                                corridor = corner_corridor
                            last_cruise_corridor = corridor
                            if turning:
                                corner_corridor = corner
                                anchor = route.popleft()
                            if not (door_entry or door_exit):
                                release_ground_step = (
                                    contact_cruise or partial(check_cruise_coast, corridor=corridor)
                                    if corridor is not None and walk_height is None and not deck_walk else None
                                )
                            submitted += int(max(map(abs, directions)) > 0.01)
                        else:
                            previous_yaw = self._rotation[1]
                            _, yaw = await self.look_at((cell_x + 0.5, y, cell_z + 0.5))
                            if release_input and abs(math.remainder(yaw - previous_yaw, 360)) >= 45:
                                # BDS can carry the previous leg's velocity through a sharp turn.
                                if not await release(budgeted=not legacy):
                                    return outcome("budget")
                                release_input = False
                                continue
                            try:
                                await send_input(True, **walk_args)
                            except _StraightWalkUnsafe:
                                return abandon("unknown", "edge_unavailable")
                            release_ground_step = None
                            submitted += 1
                        if not (door_entry or door_exit):
                            release_walk_height = walk_height
                        release_input = True
                        remaining -= 1
                        aimed_cell = None
                        if paced_walk:
                            walk_completed_ns = perf_counter_ns()
                            walk_slot_ns = _next_input_slot(send_slot_ns, walk_completed_ns)
                            # Finish a known stop before checking the goal and releasing input.
                            position = self._input_position
                            ending_walk = (remaining <= 0 or position is None or not route
                                           or reached_cell(route[0], position[0], position[2]))
                            if ending_walk:
                                await finish_walk_segment()
                            else:
                                walk_slot_ns = await wait_walk_slot(walk_slot_ns)
                                if (walk_pose != (self._last_correction_tick, self._pose_generation)
                                        or self._teleport_pending is not None):
                                    await finish_walk_segment()
                        else:
                            await asyncio.sleep(0.05)
            except _WalkInterrupted as stop:
                return stop.result
            except _FollowTargetLost:
                return abandon("unknown", "goal_unmatched")
            except _NavigationGroundSpeedLost:
                return abandon("unknown", "position_changed")
            except _VisibilityBudgetExhausted as error:
                if pending_error is error:
                    raise
                return outcome("budget")
            except TimeoutError as error:
                if not timeout.expired() or pending_error is error:
                    raise
                if pending_error is not None:
                    raise pending_error from error
                if edit_submitted:
                    return outcome("unknown")
                if passage_arrival is not None:
                    return passage_timeout_outcome()
                if follow_wake is not None:
                    return parked_status() if parked else interrupted()
                return outcome("budget")

    async def send_item_use(self, transaction) -> int:
        """Serialize an item action in the same client-tick stream as movement."""
        async with self._action_lock:
            if self._input_position is None:
                await self.wait_for_position_sync()
            return await self._send_input(False, item_use_transaction=transaction, manual_input=True)

    async def send_block_actions(
        self, actions, *, before_send: Callable[[], None] | None = None,
        build_item_use: Callable[[], object] | None = None, _commit_at_transport: bool = False,
    ) -> int:
        """Submit one or more block actions in a single player input tick."""
        async with self._action_lock:
            if self._input_position is None:
                await self.wait_for_position_sync()
            return await self._send_block_actions_owned(
                actions, before_send=before_send, build_item_use=build_item_use,
                commit_at_transport=_commit_at_transport,
            )

    async def _send_block_actions_owned(
        self, actions, *, before_send=None, build_item_use=None, commit_at_transport=False,
    ) -> int:
        item_use = None if build_item_use is None else build_item_use()
        if before_send is not None and (
            commit_at_transport or any(action == "STOP_DESTROY_BLOCK" for action, _, _ in actions)
        ):
            # Encoding or a closed stream can still reject prepared actions.
            # Transfer ownership only when the packet reaches the transport.
            return await self._send_input(False, block_actions=actions, on_transport_send=lambda _: before_send(),
                                          item_use_transaction=item_use, manual_input=True)
        return await self._send_input(False, block_actions=actions, before_send=before_send,
                                      item_use_transaction=item_use, manual_input=True)

    def _raise_server_disconnected(self) -> NoReturn:
        detail = self._server_disconnect_error
        if detail is None:
            # Reader-end callbacks run before the reader task records its
            # exception. Resolve that cause once the task has completed.
            read_result = getattr(self.packets, "_reader_end_result", None)
            if read_result is not None:
                ended, detail = read_result()
                if ended:
                    self._server_disconnect_error = detail
        message = str(detail) if detail is not None else ""
        message = message or "server disconnected during movement"
        if isinstance(detail, BaseException):
            raise ConnectionError(message) from detail
        raise ConnectionError(message)

    def _end_session(self, cause=None):
        """Mark the transport terminal and abort any in-flight movement."""
        self._server_disconnected = True
        self._server_disconnect_error = cause
        # A terminal session has no current input pose. Do not let callers
        # mistake the last predicted position for a settled movement result.
        self._input_position = None
        self.close()

    async def aclose(self):
        """Stop active movement and drain the input ticker before the transport closes."""
        ticker = self._ticker
        self.close()
        try:
            async with self._action_lock:
                pass
        finally:
            if ticker is not None:
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    def close(self):
        if self._closing:
            return
        self._closing = True
        if self._input_owner is not None:
            self.packets._revoke_player_input(self._input_owner)
        self._prediction_observers.clear()
        if self._dimensions is not None:
            self._dimensions.close()
        if self._on_input_clock_failure is None:
            self._clock.stop()
        self._clear_swimming()
        self._stop_requested = True
        self._cancel_navigation_edit()
        if self._navigation_wake is not None:
            self._navigation_wake.set()
        self._clear_manual_input()
        self._held_controls.clear()
        self._finish_jump()
        self._end_predicted_landing_observation()
        self._predicted_jump_blocks = None
        self._pending_landing = None
        self._clear_boat_input()
        self._clear_horse_input()
        self._server_grounding = None
        self._ground_correction_tick = None
        self._clear_pose_observations()
        self._updated.set()
        if self._ticker is not None:
            self._ticker.cancel()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
